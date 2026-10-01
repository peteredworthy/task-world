"""Unit tests for the pure graph command applier."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from orchestrator.graph import (
    Actor,
    ActorKind,
    boundary_manifest_hash,
    cache_authority_hash,
    canonicalize_cache_authority,
    EventEnvelope,
    FakeClock,
    GraphCommandContext,
    GraphContinuationDecision,
    GraphContinuationFacts,
    GraphContinuationIdentity,
    PatchCommandContext,
    SequentialIdGenerator,
    apply_command as apply_graph_command,
    completion_decision_passed,
    decide_graph_continuation_delivery,
    decide_graph_continuation_request,
    edges_view,
    initial_projection,
    input_bindings_view,
    leases_view,
    LEGACY_CACHE_AUTHORITY_V1,
    node_payload_view,
    node_states_view,
    output_record_payloads_view,
    project_final_invariant_blockers,
    project_graph_outcome,
    project_graph_projection_snapshot,
    project_requirement_freshness_facts,
    project_task_states,
    projection_from_checkpoint,
    projection_to_checkpoint,
    ready_nodes_view,
    reduce_event,
    reliable_plan_assignment_carrier,
    retry_not_before_by_node_view,
    RecordDecisionCommand,
)
from tests.unit.graph_test_utils import canonical_event_payload


@pytest.mark.graph_qualification
@pytest.mark.parametrize("reason", ["manual_pause", "manual_gate", "agent_execution_error"])
def test_automatic_graph_continuation_rejects_unrelated_pause(reason: str) -> None:
    decision = decide_graph_continuation_request(
        GraphContinuationFacts(state="paused", pause_reason=reason, pause_position=41),
        GraphContinuationIdentity(source="clarification_response", request_id="clarify-1"),
    )

    assert decision.disposition == "reject"


@pytest.mark.graph_qualification
def test_automatic_graph_continuation_binds_its_canonical_pause() -> None:
    requested = decide_graph_continuation_request(
        GraphContinuationFacts(
            state="paused",
            pause_reason="awaiting_user_input",
            pause_position=41,
            pause_clarification_request_id="clarify-1",
        ),
        GraphContinuationIdentity(source="clarification_response", request_id="clarify-1"),
    )

    assert requested.disposition == "apply_resume"
    assert requested.expected_pause_position == 41
    assert (
        decide_graph_continuation_delivery(
            GraphContinuationFacts(
                state="paused",
                pause_reason="manual_pause",
                pause_position=42,
                pause_clarification_request_id="clarify-1",
            ),
            requested,
        ).disposition
        == "reject"
    )


@pytest.mark.graph_qualification
def test_fast_graph_clarification_response_requires_matching_pending_pause_identity() -> None:
    identity = GraphContinuationIdentity(source="clarification_response", request_id="clarify-1")
    accepted = decide_graph_continuation_request(
        GraphContinuationFacts(
            state="active",
            pending_stop=True,
            pending_clarification_pause_position=41,
            pending_clarification_request_id="clarify-1",
        ),
        identity,
    )
    stale = decide_graph_continuation_request(
        GraphContinuationFacts(
            state="active",
            pending_stop=True,
            pending_clarification_pause_position=41,
            pending_clarification_request_id="clarify-2",
        ),
        identity,
    )

    assert accepted.disposition == "apply_resume"
    assert accepted.expected_pause_position == 41
    assert stale.disposition == "reject"


@pytest.mark.graph_qualification
def test_duplicate_graph_continuation_rearms_without_second_resume_edge() -> None:
    requested = GraphContinuationDecision(
        disposition="apply_resume",
        identity=GraphContinuationIdentity(
            source="clarification_response",
            request_id="clarify-1",
            pause_position=41,
            pause_obligation_id="signal:41",
        ),
        expected_pause_reason="awaiting_user_input",
        expected_pause_position=41,
    )

    decision = decide_graph_continuation_delivery(
        GraphContinuationFacts(
            state="active",
            pause_obligation_id="signal:41",
            pause_edge_position=52,
            pause_receipt_position=53,
            pause_clarification_request_id="clarify-1",
            accepted_resume_position=60,
            resume_edge_position=61,
            resume_receipt_position=62,
            latest_lifecycle_position=61,
            physical_owner=False,
        ),
        requested,
    )

    assert decision.disposition == "rearm_physical"


@pytest.mark.graph_qualification
def test_duplicate_graph_continuation_noops_when_physical_owner_exists() -> None:
    requested = GraphContinuationDecision(
        disposition="apply_resume",
        identity=GraphContinuationIdentity(
            source="clarification_response",
            request_id="clarify-1",
            pause_position=41,
            pause_obligation_id="signal:41",
        ),
        expected_pause_reason="awaiting_user_input",
        expected_pause_position=41,
    )

    decision = decide_graph_continuation_delivery(
        GraphContinuationFacts(
            state="active",
            pause_obligation_id="signal:41",
            pause_edge_position=52,
            pause_receipt_position=53,
            pause_clarification_request_id="clarify-1",
            accepted_resume_position=60,
            resume_edge_position=61,
            resume_receipt_position=62,
            latest_lifecycle_position=61,
            physical_owner=True,
        ),
        requested,
    )

    assert decision.disposition == "noop"


@pytest.mark.graph_qualification
def test_automatic_clarification_cannot_retry_completed_graph_finalization() -> None:
    requested = GraphContinuationDecision(
        disposition="apply_resume",
        identity=GraphContinuationIdentity(
            source="clarification_response",
            request_id="clarify-1",
            pause_obligation_id="signal:41",
        ),
        expected_pause_reason="awaiting_user_input",
        expected_pause_position=41,
    )

    decision = decide_graph_continuation_delivery(
        GraphContinuationFacts(state="completed", finalization_receipt=False), requested
    )

    assert decision.disposition == "reject"
    assert decision.reason == "graph is completed"


@pytest.mark.graph_qualification
def test_operator_continuation_retries_missing_completed_finalization_receipt() -> None:
    requested = GraphContinuationDecision(
        disposition="apply_resume",
        identity=GraphContinuationIdentity(source="operator", request_id="operator-1"),
    )

    missing = decide_graph_continuation_delivery(
        GraphContinuationFacts(state="completed", finalization_receipt=False),
        requested,
        operator_authorized=True,
    )
    present = decide_graph_continuation_delivery(
        GraphContinuationFacts(state="completed", finalization_receipt=True),
        requested,
        operator_authorized=True,
    )

    assert missing.disposition == "retry_finalization"
    assert present.disposition == "reject"


@pytest.mark.graph_qualification
@pytest.mark.parametrize(
    "changed",
    [
        {"pause_obligation_id": "signal:42"},
        {"pause_clarification_request_id": "clarify-2"},
        {"accepted_resume_position": None},
        {"resume_edge_position": None},
        {"resume_receipt_position": None},
        {"latest_lifecycle_position": 63},
    ],
)
def test_active_graph_does_not_rearm_stale_clarification_continuation(
    changed: dict[str, object],
) -> None:
    requested = GraphContinuationDecision(
        disposition="apply_resume",
        identity=GraphContinuationIdentity(
            source="clarification_response",
            request_id="clarify-1",
            pause_position=41,
            pause_obligation_id="signal:41",
        ),
        expected_pause_reason="awaiting_user_input",
        expected_pause_position=41,
    )
    facts = GraphContinuationFacts(
        state="active",
        pause_obligation_id="signal:41",
        pause_edge_position=52,
        pause_receipt_position=53,
        pause_clarification_request_id="clarify-1",
        accepted_resume_position=60,
        resume_edge_position=61,
        resume_receipt_position=62,
        latest_lifecycle_position=61,
    ).model_copy(update=changed)

    assert decide_graph_continuation_delivery(facts, requested).disposition == "reject"


def node_state(projection: Any, node_id: str) -> str | None:
    return node_states_view(projection).get(node_id)


def node_retry_not_before(projection: Any, node_id: str) -> str | None:
    return retry_not_before_by_node_view(projection).get(node_id)


def input_binding_for_port(projection: Any, node_id: str, port: str) -> Any:
    return input_bindings_view(projection).get(node_id, {}).get(port)


def input_bindings_for_node(projection: Any, node_id: str) -> tuple[Any, ...]:
    return tuple(input_bindings_view(projection).get(node_id, {}).values())


def iter_edges(projection: Any) -> tuple[Any, ...]:
    return tuple(edges_view(projection).values())


def _event(
    event_type: str,
    payload: dict[str, Any],
    position: int = -1,
    *,
    canonicalize: bool = True,
) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"{event_type}-{position}",
        run_id="run-1",
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=FakeClock().now(),
        payload=canonical_event_payload(event_type, payload) if canonicalize else payload,
    )


def _project(events: list[EventEnvelope]):
    projection = initial_projection()
    for event in events:
        projection = reduce_event(projection, event)
    return projection


def _with_routine_requirement(
    events: list[EventEnvelope], requirement_id: str
) -> list[EventEnvelope]:
    position = max(event.position for event in events) + 1
    node_id = f"requirement-{requirement_id}"
    return [
        *events,
        _event(
            "node_created",
            {"node_id": node_id, "kind": "requirement", "state": "completed"},
            position,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": node_id,
                "record_kind": "graph_record",
                "record_type": "requirement_record",
                "producer_node_id": node_id,
                "port": "requirement",
                "schema": "RequirementRecord",
                "value": {"id": requirement_id, "text": requirement_id, "source": "routine"},
            },
            position + 1,
        ),
    ]


def _legacy_has_passed_completion_decision(events: list[EventEnvelope]) -> bool:
    for event in events:
        if event.event_type != "output_record_accepted":
            continue
        if event.payload.get("record_type") != "completion_decision":
            continue
        if event.payload.get("port") != "completion_decision":
            continue
        value = event.payload.get("value")
        if isinstance(value, dict) and value.get("status") == "passed":
            return True
    return False


def _legacy_retry_not_before(events: list[EventEnvelope], node_id: str) -> str | None:
    retry_not_before: str | None = None
    for event in events:
        if event.event_type != "runtime_retry_scheduled":
            continue
        if event.payload.get("node_id") != node_id:
            continue
        value = event.payload.get("retry_not_before")
        retry_not_before = value if isinstance(value, str) and value else None
    return retry_not_before


def _apply(
    events: list[EventEnvelope],
    command_type: str,
    payload: dict[str, Any] | None = None,
    context: GraphCommandContext | None = None,
) -> list[EventEnvelope]:
    clock = FakeClock()
    return apply_command(
        _project(events),
        events,
        command_type,
        payload or {},
        context or _default_context(events, command_type),
        clock,
        SequentialIdGenerator(),
    )


def _apply_from_checkpoint(
    events: list[EventEnvelope],
    command_type: str,
    payload: dict[str, Any] | None = None,
) -> list[EventEnvelope]:
    projection = projection_from_checkpoint(projection_to_checkpoint(_project(events)))
    return apply_command(
        projection,
        events,
        command_type,
        payload or {},
        _default_context(events, command_type),
        FakeClock(),
        SequentialIdGenerator(),
    )


def apply_command(
    projection: Any,
    events: list[EventEnvelope],
    command_type: str,
    payload: dict[str, Any],
    context: GraphCommandContext,
    clock: FakeClock,
    id_gen: SequentialIdGenerator,
) -> list[EventEnvelope]:
    return apply_graph_command(
        projection,
        events,
        command_type,
        payload,
        context,
        clock,
        id_gen,
    )


def _default_context(
    events: list[EventEnvelope],
    command_type: str,
) -> GraphCommandContext:
    run_id = events[-1].run_id if events else "run-1"
    current_position = max((event.position for event in events), default=-1)
    if command_type == "submit_patch":
        return PatchCommandContext(
            run_id=run_id,
            current_graph_position=current_position,
            proposed_by_node_id="planner-1",
            actor_role="planner",
        )
    return GraphCommandContext(
        run_id=run_id,
        current_graph_position=current_position,
    )


@pytest.mark.parametrize("target_state", ["leased", "running", "completed"])
def test_submit_patch_rejects_edge_into_started_target(target_state: str) -> None:
    events = [
        _event(
            "node_created", {"node_id": "worker-source", "kind": "worker", "state": "completed"}, 0
        ),
        _event(
            "node_created",
            {"node_id": "verifier-target", "kind": "verifier", "state": target_state},
            1,
        ),
    ]
    emitted = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "patch-late-edge",
            "base_graph_position": 1,
            "ops": [
                {
                    "op": "create_edge",
                    "edge_id": "late-dependency",
                    "from_node_id": "worker-source",
                    "from_port": "candidate",
                    "to_node_id": "verifier-target",
                    "to_port": "candidate_under_test",
                    "required": True,
                }
            ],
        },
    )

    assert [item.event_type for item in emitted] == ["graph_patch_rejected"]
    assert f"verifier-target ({target_state})" in emitted[0].payload["reason"]


def test_submit_patch_rejects_unavailable_check_before_projection_and_replays_valid_command() -> (
    None
):
    base_events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-1",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "dynamic-feature",
                    "name": "Dynamic feature",
                    "content_hash": "routine-hash",
                    "step_count": 1,
                    "task_count": 1,
                    "dynamic_feature": {"hidden_oracle_command": ""},
                },
            },
            1,
        ),
    ]
    unavailable = _apply(
        base_events,
        "submit_patch",
        {
            "patch_id": "patch-unavailable-check",
            "base_graph_position": 1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "check-unavailable",
                        "kind": "check",
                        "role": "check",
                        "command_binding": "dynamic_feature_hidden_oracle",
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in unavailable] == ["graph_patch_rejected"]
    assert (
        unavailable[0]
        .payload["reason"]
        .startswith("check command binding 'dynamic_feature_hidden_oracle' unavailable")
    )
    assert node_payload_view(_project([*base_events, *unavailable]), "check-unavailable") is None

    accepted = _apply(
        base_events,
        "submit_patch",
        {
            "patch_id": "patch-concrete-check",
            "base_graph_position": 1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "check-concrete",
                        "kind": "check",
                        "role": "check",
                        "command_definition": {"cmd": "printf valid"},
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in accepted] == [
        "graph_patch_accepted",
        "node_created",
    ]
    replayed = _project([*base_events, *accepted])
    assert node_payload_view(replayed, "check-concrete")["command_definition"] == {
        "cmd": "printf valid"
    }


def _callback_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "node_id": "worker-1",
        "execution_id": "exec-1",
        "lease_id": "lease-1",
        "lease_generation": 1,
        "base_snapshot_id": "S0",
        "observed_graph_position": 1,
        "idempotency_key": "key-1",
        "payload_hash": "hash-a",
        "payload": {
            "payload_hash": "hash-a",
            "output_records": [
                {
                    "record_id": "candidate-1",
                    "record_kind": "output",
                    "record_type": "candidate",
                    "producer_node_id": "worker-1",
                    "port": "candidate",
                    "schema": "ImplementationCandidate",
                    "candidate_id": "candidate-1",
                    "value": {"summary": "done"},
                },
                {
                    "record_id": "file-state-1",
                    "record_kind": "file_state",
                    "producer_node_id": "worker-1",
                    "port": "file_state",
                    "schema": "FileStateRecord",
                    "snapshot_id": "snapshot-1",
                    "base_snapshot_id": "S0",
                    "verdict": "captured",
                },
            ],
        },
    }
    payload.update(overrides)
    return payload


def test_command_raw_event_scan_count_is_bounded() -> None:
    commands_source = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "orchestrator"
        / "graph"
        / "commands"
        / "schedule.py"
    ).read_text()

    assert commands_source.count("for event in events") <= 2


def test_projection_fields_match_legacy_scans_for_completion_and_retry() -> None:
    completion_events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "gate-final", "kind": "final_gate", "state": "ready"}, 1
        ),
    ]
    decision_events = _apply(
        completion_events,
        "evaluate_final_gate",
        {"node_id": "gate-final", "record_id": "decision-1"},
    )
    completion_stream = [*completion_events, *decision_events]
    completion_projection = _project(completion_stream)

    assert completion_decision_passed(completion_projection) is True
    assert completion_decision_passed(
        completion_projection
    ) == _legacy_has_passed_completion_decision(completion_stream)

    retry_events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]
    clock = FakeClock()
    retry_output = apply_command(
        _project(retry_events),
        retry_events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
            "retry_backoff_seconds": 60,
        },
        _default_context(retry_events, "agent_died"),
        clock,
        SequentialIdGenerator(),
    )
    retry_stream = [*retry_events, *retry_output]
    retry_projection = _project(retry_stream)

    assert node_retry_not_before(retry_projection, "worker-1") == _legacy_retry_not_before(
        retry_stream, "worker-1"
    )


def _active_lease_events() -> list[EventEnvelope]:
    return [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event("lease_granted", {"node_id": "worker-1", "lease_id": "lease-1", "generation": 1}, 2),
    ]


def _active_lease_events_with_resource_claims(
    resource_claims: list[dict[str, Any]],
) -> list[EventEnvelope]:
    return [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "resource_claims": resource_claims,
            },
            2,
        ),
    ]


def _planner_active_lease_events() -> list[EventEnvelope]:
    return [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "planner-1", "kind": "planner", "role": "planner", "state": "running"},
            1,
        ),
        _event(
            "lease_granted",
            {"node_id": "planner-1", "lease_id": "lease-1", "generation": 1},
            2,
        ),
    ]


def _leased_lease_events() -> list[EventEnvelope]:
    return [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "leased"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
                "base_snapshot_id": "S0",
            },
            2,
        ),
    ]


def test_lifecycle_legal_transitions() -> None:
    cases = [
        ([], "accept_run", "queued"),
        ([_event("run_lifecycle_changed", {"to_state": "queued"}, 0)], "start", "active"),
        ([_event("run_lifecycle_changed", {"to_state": "active"}, 0)], "pause", "pausing"),
        ([_event("run_lifecycle_changed", {"to_state": "pausing"}, 0)], "pause", "paused"),
        ([_event("run_lifecycle_changed", {"to_state": "paused"}, 0)], "resume", "resuming"),
        ([_event("run_lifecycle_changed", {"to_state": "resuming"}, 0)], "resume", "active"),
        ([_event("run_lifecycle_changed", {"to_state": "active"}, 0)], "cancel", "cancelling"),
        ([_event("run_lifecycle_changed", {"to_state": "paused"}, 0)], "cancel", "cancelling"),
        ([_event("run_lifecycle_changed", {"to_state": "cancelling"}, 0)], "cancel", "cancelled"),
        ([_event("run_lifecycle_changed", {"to_state": "active"}, 0)], "complete", "completed"),
        ([_event("run_lifecycle_changed", {"to_state": "queued"}, 0)], "fail", "failed"),
    ]

    for events, command_type, expected_state in cases:
        output = _apply(events, command_type)

        lifecycle_event = next(
            event for event in output if event.event_type == "run_lifecycle_changed"
        )
        assert lifecycle_event.payload["to_state"] == expected_state


def test_cancel_revokes_active_lease_and_cancels_running_node() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 2,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    output = _apply(events, "cancel")

    assert [event.event_type for event in output] == [
        "run_lifecycle_changed",
        "lease_revoked",
        "node_state_changed",
    ]
    assert output[1].payload == {
        "node_id": "worker-1",
        "lease_id": "lease-1",
        "trigger": "cancel_command_accepted",
        "reason": "run_cancelled",
        "generation": 2,
        "execution_id": "exec-1",
    }
    assert output[2].payload == {
        "node_id": "worker-1",
        "new_state": "cancelled",
        "trigger": "run_cancelled",
        "reason": "run_cancelled",
    }

    projected = _project([*events, *output])
    assert leases_view(projected)["lease-1"].state == "revoked"
    assert node_state(projected, "worker-1") == "cancelled"


def test_cancel_revokes_suspended_lease_without_reopening_terminal_node() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "paused"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "failed"}, 1),
        _event("lease_granted", {"node_id": "worker-1", "lease_id": "lease-1"}, 2),
        _event("lease_suspended", {"node_id": "worker-1", "lease_id": "lease-1"}, 3),
    ]

    output = _apply(events, "cancel")

    assert [event.event_type for event in output] == ["run_lifecycle_changed", "lease_revoked"]
    projected = _project([*events, *output])
    assert leases_view(projected)["lease-1"].state == "revoked"
    assert node_state(projected, "worker-1") == "failed"


def test_record_heartbeat_renews_active_lease() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 2,
                "execution_id": "exec-1",
                "expires_at": "2026-01-01T00:01:00+00:00",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "record_heartbeat",
        {"lease_id": "lease-1", "node_id": "worker-1", "ttl_seconds": 120},
    )

    assert [event.event_type for event in output] == ["heartbeat_recorded", "lease_renewed"]
    assert output[0].payload == {
        "lease_id": "lease-1",
        "node_id": "worker-1",
        "observed_at": "2026-01-01T00:00:00+00:00",
        "expires_at": "2026-01-01T00:02:00+00:00",
        "generation": 2,
        "execution_id": "exec-1",
    }
    assert output[1].payload == output[0].payload

    projected = _project([*events, *output])
    assert leases_view(projected)["lease-1"].state == "active"
    assert leases_view(projected)["lease-1"].expires_at == "2026-01-01T00:02:00+00:00"


def test_record_heartbeat_rejects_non_active_lease() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event("lease_granted", {"node_id": "worker-1", "lease_id": "lease-1"}, 2),
        _event("lease_suspended", {"node_id": "worker-1", "lease_id": "lease-1"}, 3),
    ]

    output = _apply(
        events,
        "record_heartbeat",
        {"lease_id": "lease-1", "node_id": "worker-1"},
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload == {
        "command_type": "record_heartbeat",
        "reason": "lease_not_active:suspended",
    }


def test_lifecycle_illegal_transition_rejected() -> None:
    output = _apply([_event("run_lifecycle_changed", {"to_state": "queued"}, 0)], "complete")

    assert output[0].event_type == "command_rejected"
    assert output[0].payload["command_type"] == "complete"


def test_lifecycle_complete_rejected_with_final_blocker_evidence() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "task-1",
            },
            1,
        ),
    ]

    output = _apply(events, "complete")

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload == {
        "command_type": "complete",
        "reason": "final invariant blockers remain",
        "blockers": [
            {
                "kind": "task_not_accepted",
                "reason": "task region has not reached accepted",
                "task_region_id": "task-1",
                "state": "pending",
            }
        ],
    }


def test_lifecycle_complete_rejects_open_runner_attempt() -> None:
    baseline_entries = [
        {
            "path": "src/app.py",
            "kind": "tracked",
            "status": "clean",
            "fingerprint": "sha256:" + "a" * 64,
            "file_type": "file",
        }
    ]
    tree_sha = "a" * 40
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "running"},
            1,
        ),
        _event(
            "lease_granted",
            {
                "lease_id": "lease-1",
                "node_id": "worker-1",
                "generation": 1,
                "execution_id": "execution-1",
            },
            2,
        ),
        _event(
            "runner_baseline_recorded",
            {
                "execution_id": "execution-1",
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "lease_generation": 1,
                "baseline_snapshot_id": "snapshot-1",
                "baseline_tree_sha": tree_sha,
                "entries": baseline_entries,
                "boundary_hash": boundary_manifest_hash(tree_sha, baseline_entries),
                "cache_roots": [],
            },
            3,
        ),
    ]

    output = _apply(events, "complete")

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload == {
        "command_type": "complete",
        "reason": "runner execution attempts remain open",
    }


def test_lifecycle_complete_accepts_clean_graph_without_blockers() -> None:
    output = _apply([_event("run_lifecycle_changed", {"to_state": "active"}, 0)], "complete")

    assert [event.event_type for event in output] == [
        "output_record_accepted",
        "run_lifecycle_changed",
    ]
    assert output[0].payload["record_type"] == "completion_decision"
    assert output[0].payload["producer_node_id"] == "run_lifecycle"
    assert output[0].payload["port"] == "completion_decision"
    assert output[0].payload["schema"] == "CompletionDecision"
    assert output[0].payload["value"] == {"status": "passed", "blockers": []}
    assert output[0].payload["provenance"] == {"source": "lifecycle_complete"}
    assert output[1].payload["to_state"] == "completed"


def test_evaluate_final_gate_emits_blocked_completion_decision() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "gate-final", "kind": "final_gate", "state": "ready"}, 1
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "task-1",
            },
            2,
        ),
    ]

    output = _apply(events, "evaluate_final_gate", {"node_id": "gate-final"})

    assert [event.event_type for event in output] == [
        "output_record_accepted",
        "node_state_changed",
    ]
    decision = output[0].payload
    assert decision["record_type"] == "completion_decision"
    assert decision["producer_node_id"] == "gate-final"
    assert decision["port"] == "completion_decision"
    assert decision["schema"] == "CompletionDecision"
    assert decision["value"] == {
        "status": "blocked",
        "blockers": [
            {
                "kind": "task_not_accepted",
                "reason": "task region has not reached accepted",
                "task_region_id": "task-1",
                "state": "pending",
            }
        ],
    }
    assert output[1].payload == {
        "node_id": "gate-final",
        "new_state": "completed",
        "trigger": "final_gate_evaluated",
        "completion_status": "blocked",
        "completion_decision_record_id": decision["record_id"],
    }


def test_evaluate_final_gate_releases_runtime_lease_when_present() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "gate-final", "kind": "final_gate", "state": "ready"}, 1
        ),
    ]

    output = _apply(
        events,
        "evaluate_final_gate",
        {
            "node_id": "gate-final",
            "lease_id": "lease-final",
            "lease_generation": 2,
        },
    )

    assert [event.event_type for event in output] == [
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]
    assert output[2].payload == {
        "node_id": "gate-final",
        "lease_id": "lease-final",
        "generation": 2,
    }


def _declared_final_gate_plan_events(producer: str, *, start: int) -> list[EventEnvelope]:
    """Select the fixture plan explicitly; report tags confer no plan authority."""
    payloads = [
        ("node_created", {"node_id": "routine-snapshot", "kind": "artifact", "state": "completed"}),
        (
            "output_record_accepted",
            {
                "record_id": "schema-plan",
                "record_kind": "graph_record",
                "record_type": "semantic_schema_declaration",
                "producer_node_id": "routine-snapshot",
                "port": "semantic_schema_declaration",
                "schema": "SemanticSchemaDeclaration",
                "value": {
                    "schema_id": "plan",
                    "version": 1,
                    "semantic_role": "implementation_plan",
                    "authority": "routine_snapshot",
                    "json_schema": {"type": "object"},
                },
            },
        ),
        (
            "node_created",
            {
                "node_id": "plan-verifier",
                "kind": "verifier",
                "state": "completed",
                "semantic_stage": "plan_verification",
                "semantic_schema_id": "plan",
                "semantic_schema_version": 1,
            },
        ),
        (
            "edge_created",
            {
                "edge_id": "plan-selection",
                "from_node_id": producer,
                "from_port": "semantic_artifact",
                "to_node_id": "plan-verifier",
                "to_port": "semantic_artifact",
            },
        ),
        (
            "input_bound",
            {
                "edge_id": "plan-selection",
                "to_node_id": "plan-verifier",
                "to_port": "semantic_artifact",
                "record_ids": ["accepted-plan"],
                "bound_at_position": start,
            },
        ),
    ]
    return [
        _event(kind, payload, position) for position, (kind, payload) in enumerate(payloads, start)
    ]


def test_evaluate_final_gate_rejects_unbound_globally_tagged_semantic_reports() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "gate-final",
                "kind": "final_gate",
                "state": "ready",
                "declared_batch_ids": ["batch-1"],
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "tagged-batch-verifier",
                "kind": "verifier",
                "state": "completed",
                "semantic_stage": "effectful_batch",
                "declared_batch_id": "batch-1",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "tagged-final-audit",
                "kind": "verifier",
                "state": "completed",
                "semantic_stage": "final_audit",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "accepted-plan",
                "record_kind": "graph_record",
                "record_type": "semantic_artifact",
                "schema_version": 1,
                "producer_node_id": "planner-plan",
                "port": "semantic_artifact",
                "schema": "SemanticArtifact",
                "value": {
                    "semantic_role": "implementation_plan",
                    "schema_id": "plan",
                    "schema_version": 1,
                    "content": {"batches": [{"batch_id": "batch-1"}]},
                    "authority_status": "accepted",
                },
            },
            4,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "tagged-batch-report",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "tagged-batch-verifier",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-1",
                "outcome": "passed",
                "value": {"outcome": "passed"},
            },
            5,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "tagged-audit-report",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "tagged-final-audit",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "audit-1",
                "outcome": "passed",
                "value": {"outcome": "passed"},
            },
            6,
        ),
    ]

    events.append(
        _event(
            "node_created", {"node_id": "planner-plan", "kind": "planner", "state": "completed"}, 7
        )
    )
    events.extend(_declared_final_gate_plan_events("planner-plan", start=8))
    output = _apply(events, "evaluate_final_gate", {"node_id": "gate-final"})
    blockers = output[0].payload["value"]["blockers"]

    assert {blocker["kind"] for blocker in blockers} >= {
        "missing_declared_batch_verification",
        "missing_final_independent_audit",
    }


def test_evaluate_join_emits_join_result_and_releases_lease() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "completed"}, 1),
        _event("node_created", {"node_id": "check-1", "kind": "check", "state": "completed"}, 2),
        _event(
            "node_created",
            {"node_id": "join-1", "kind": "join", "role": "join", "state": "ready"},
            3,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-worker-join",
                "to_node_id": "join-1",
                "to_port": "source_record_1",
                "record_ids": ["candidate-1"],
            },
            4,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-check-join",
                "to_node_id": "join-1",
                "to_port": "source_record_2",
                "record_ids": ["check-result-1"],
            },
            5,
        ),
    ]

    output = _apply(
        events,
        "evaluate_join",
        {
            "node_id": "join-1",
            "lease_id": "lease-join",
            "lease_generation": 1,
        },
    )

    assert [event.event_type for event in output] == [
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]
    join_result = output[0].payload
    assert join_result["record_type"] == "join_result"
    assert join_result["producer_node_id"] == "join-1"
    assert join_result["port"] == "join_result"
    assert join_result["schema"] == "JoinResult"
    assert join_result["value"] == {
        "status": "ready",
        "source_record_ids": ["candidate-1", "check-result-1"],
    }
    assert output[1].payload["new_state"] == "completed"
    assert output[1].payload["trigger"] == "join_evaluated"
    assert output[2].payload == {
        "node_id": "join-1",
        "lease_id": "lease-join",
        "generation": 1,
    }


def test_evaluate_final_gate_passed_decision_allows_lifecycle_completion() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "gate-final", "kind": "final_gate", "state": "ready"}, 1
        ),
    ]

    decision_events = _apply(
        events,
        "evaluate_final_gate",
        {"node_id": "gate-final", "record_id": "decision-1"},
    )
    completion = _apply([*events, *decision_events], "complete")

    assert decision_events[0].payload["value"] == {"status": "passed", "blockers": []}
    assert [event.event_type for event in completion] == ["run_lifecycle_changed"]
    assert completion[0].payload["to_state"] == "completed"


def _exact_final_gate_candidate_events(
    label: str,
    *,
    start: int,
    acceptance_status: str = "passed",
) -> list[EventEnvelope]:
    worker = f"worker-{label}"
    check = f"check-{label}"
    verifier = f"verifier-{label}"
    acceptance = f"acceptance-{label}"
    audit = f"audit-{label}"
    gate = f"gate-{label}"
    candidate = f"candidate-{label}"
    file_state = f"file-{label}"
    check_result = f"check-result-{label}"
    report = f"report-{label}"
    receipt = f"receipt-{label}"
    audit_report = f"audit-report-{label}"
    position = start
    events: list[EventEnvelope] = []

    def emit(event_type: str, payload: dict[str, Any]) -> None:
        nonlocal position
        events.append(_event(event_type, payload, position))
        position += 1

    for payload in (
        {
            "node_id": worker,
            "kind": "worker",
            "state": "completed",
            "task_region_id": "batch-1",
            "semantic_stage": "effectful_batch",
            "declared_batch_id": "batch-1",
        },
        {
            "node_id": check,
            "kind": "check",
            "state": "completed",
            "task_region_id": "batch-1",
            "semantic_stage": "effectful_batch",
            "declared_batch_id": "batch-1",
        },
        {
            "node_id": verifier,
            "kind": "verifier",
            "state": "completed",
            "task_region_id": "batch-1",
            "semantic_stage": "effectful_batch",
            "declared_batch_id": "batch-1",
        },
        {
            "node_id": acceptance,
            "kind": "check",
            "state": "completed",
            "task_region_id": "batch-1",
            "semantic_stage": "final_acceptance",
            "command_binding": "dynamic_feature_acceptance",
        },
        {
            "node_id": audit,
            "kind": "verifier",
            "state": "completed",
            "task_region_id": "batch-1",
            "semantic_stage": "final_audit",
        },
        {
            "node_id": gate,
            "kind": "final_gate",
            "state": "ready",
            "declared_batch_ids": ["batch-1"],
        },
    ):
        emit("node_created", payload)

    selector_report = {
        "record_type": "verification_report",
        "schema": "VerificationReport",
        "outcome": "passed",
    }
    for edge in (
        {
            "edge_id": f"edge-{worker}-{verifier}",
            "from_node_id": worker,
            "from_port": "candidate",
            "to_node_id": verifier,
            "to_port": "candidate_under_test",
            "required": True,
            "accepted_record_selector": {
                "record_type": "candidate",
                "schema": "ImplementationCandidate",
            },
        },
        {
            "edge_id": f"edge-{check}-{verifier}",
            "from_node_id": check,
            "from_port": "check_result",
            "to_node_id": verifier,
            "to_port": "check_result_1",
            "required": True,
            "accepted_record_selector": {
                "record_type": "check_result",
                "schema": "CheckResult",
                "status": "passed",
            },
        },
        *(
            {
                "edge_id": f"edge-{verifier}-{target}",
                "from_node_id": verifier,
                "from_port": "verification_report",
                "to_node_id": target,
                "to_port": "verification_report_batch_1",
                "required": True,
                "accepted_record_selector": selector_report,
            }
            for target in (acceptance, audit, gate)
        ),
        *(
            {
                "edge_id": f"edge-{acceptance}-{target}",
                "from_node_id": acceptance,
                "from_port": "check_result",
                "to_node_id": target,
                "to_port": "dynamic_feature_acceptance",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            }
            for target in (audit, gate)
        ),
        {
            "edge_id": f"edge-{audit}-{gate}",
            "from_node_id": audit,
            "from_port": "verification_report",
            "to_node_id": gate,
            "to_port": "verification_report_final_audit",
            "required": True,
            "accepted_record_selector": selector_report,
        },
    ):
        emit("edge_created", edge)

    emit(
        "file_state_accepted",
        {
            "record_id": file_state,
            "record_kind": "file_state",
            "record_type": "file_state",
            "producer_node_id": worker,
            "port": "file_state",
            "schema": "FileStateRecord",
            "snapshot_id": f"snapshot-{label}",
            "candidate_id": candidate,
            "task_region_id": "batch-1",
            "verdict": "captured",
        },
    )
    emit(
        "output_record_accepted",
        {
            "record_id": candidate,
            "record_kind": "output",
            "record_type": "candidate",
            "producer_node_id": worker,
            "port": "candidate",
            "schema": "ImplementationCandidate",
            "candidate_id": candidate,
            "task_region_id": "batch-1",
            "file_state_record_ids": [file_state],
            "value": {"summary": label, "file_state_record_ids": [file_state]},
        },
    )
    check_value = {
        "status": "passed",
        "classification": "passed",
        "command_id": check,
        "command_text": "true",
        "command": {"argv": ["true"]},
        "worktree_path": "/work",
        "base_snapshot_id": f"snapshot-{label}",
        "execution_snapshot_id": f"snapshot-{label}",
        "execution_id": f"execution-{label}",
        "exit_code": 0,
        "duration_ms": 1,
        "stdout_tail": "",
        "stderr_tail": "",
        "stdout_truncated": False,
        "stderr_truncated": False,
        "timeout_seconds": 1.0,
        "environment_policy": {},
    }
    emit(
        "output_record_accepted",
        {
            "record_id": check_result,
            "record_kind": "output",
            "record_type": "check_result",
            "producer_node_id": check,
            "port": "check_result",
            "schema": "CheckResult",
            "candidate_id": candidate,
            "task_region_id": "batch-1",
            "attempt_number": 1,
            "candidate_record_ids": [candidate],
            "file_state_record_ids": [file_state],
            "evaluated_record_ids": [candidate, file_state],
            "value": check_value,
        },
    )
    emit(
        "output_record_accepted",
        {
            "record_id": report,
            "record_kind": "verification",
            "record_type": "verification_report",
            "producer_node_id": verifier,
            "port": "verification_report",
            "schema": "VerificationReport",
            "candidate_id": candidate,
            "candidate_record_ids": [candidate],
            "file_state_record_ids": [file_state],
            "evaluated_record_ids": [check_result, candidate, file_state],
            "outcome": "passed",
            "value": {"outcome": "passed"},
        },
    )
    emit(
        "verification_passed",
        {
            "node_id": verifier,
            "verifier_node_id": verifier,
            "candidate_id": candidate,
            "task_region_id": "batch-1",
            "record_id": report,
            "outcome": "passed",
            "value": {"outcome": "passed"},
        },
    )
    receipt_value = {
        **check_value,
        "status": acceptance_status,
        "classification": acceptance_status,
        "command_id": "dynamic-feature-acceptance",
        "command_binding": "dynamic_feature_acceptance",
        "verification_report_record_ids": [report],
        "evaluated_record_ids": [report, check_result, candidate, file_state],
    }
    emit(
        "output_record_accepted",
        {
            "record_id": receipt,
            "record_kind": "output",
            "record_type": "check_result",
            "producer_node_id": acceptance,
            "port": "check_result",
            "schema": "CheckResult",
            "candidate_id": candidate,
            "task_region_id": "batch-1",
            "attempt_number": 1,
            "candidate_record_ids": [candidate],
            "file_state_record_ids": [file_state],
            "verification_report_record_ids": [report],
            "evaluated_record_ids": [report, check_result, candidate, file_state],
            "value": receipt_value,
        },
    )
    if acceptance_status == "passed":
        emit(
            "output_record_accepted",
            {
                "record_id": audit_report,
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": audit,
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": candidate,
                "candidate_record_ids": [candidate],
                "file_state_record_ids": [file_state],
                "evaluated_record_ids": [
                    receipt,
                    report,
                    check_result,
                    candidate,
                    file_state,
                ],
                "outcome": "passed",
                "value": {"outcome": "passed"},
            },
        )

    bindings = [
        (verifier, "candidate_under_test", [candidate]),
        (verifier, "check_result_1", [check_result]),
        (acceptance, "verification_report_batch_1", [report]),
        (audit, "verification_report_batch_1", [report]),
        (gate, "verification_report_batch_1", [report]),
    ]
    if acceptance_status == "passed":
        bindings.extend(
            [
                (audit, "dynamic_feature_acceptance", [receipt]),
                (gate, "dynamic_feature_acceptance", [receipt]),
                (gate, "verification_report_final_audit", [audit_report]),
            ]
        )
    for node_id, port, record_ids in bindings:
        emit(
            "input_bound",
            {"to_node_id": node_id, "to_port": port, "record_ids": record_ids},
        )
    return events


def test_final_gate_excludes_stale_acceptance_after_distinct_corrected_candidate() -> None:
    plan_events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "plan", "kind": "planner", "state": "completed"},
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "accepted-plan",
                "record_kind": "graph_record",
                "record_type": "semantic_artifact",
                "producer_node_id": "plan",
                "port": "semantic_artifact",
                "schema": "SemanticArtifact",
                "value": {
                    "semantic_role": "implementation_plan",
                    "schema_id": "plan",
                    "schema_version": 1,
                    "content": {"batches": [{"batch_id": "batch-1"}]},
                    "authority_status": "accepted",
                },
            },
            2,
        ),
    ]
    plan_events.extend(_declared_final_gate_plan_events("plan", start=3))
    candidate_a_events = _exact_final_gate_candidate_events(
        "a", start=max(event.position for event in plan_events) + 1
    )
    a_result = _apply(
        [*plan_events, *candidate_a_events],
        "evaluate_final_gate",
        {"node_id": "gate-a"},
    )
    assert a_result[0].payload["value"] == {"status": "passed", "blockers": []}

    retire_start = max(event.position for event in candidate_a_events) + 1
    retired_a = [
        _event(
            "node_retired",
            {"node_id": f"{kind}-a", "reason": "superseded_by_candidate_b"},
            retire_start + index,
        )
        for index, kind in enumerate(("worker", "check", "verifier", "acceptance", "audit", "gate"))
    ]
    failed_b_events = _exact_final_gate_candidate_events(
        "b",
        start=retire_start + len(retired_a),
        acceptance_status="failed",
    )
    stale_bindings = [
        _event(
            "input_bound",
            {
                "to_node_id": "gate-b",
                "to_port": "dynamic_feature_acceptance",
                "record_ids": ["receipt-a"],
            },
            max(event.position for event in failed_b_events) + 1,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "gate-b",
                "to_port": "verification_report_final_audit",
                "record_ids": ["audit-report-a"],
            },
            max(event.position for event in failed_b_events) + 2,
        ),
    ]
    stale_graph = [
        *plan_events,
        *candidate_a_events,
        *retired_a,
        *failed_b_events,
        *stale_bindings,
    ]
    blocked = _apply(stale_graph, "evaluate_final_gate", {"node_id": "gate-b"})
    blocker_kinds = {item["kind"] for item in blocked[0].payload["value"]["blockers"]}
    assert blocker_kinds >= {
        "missing_dynamic_feature_acceptance",
        "missing_final_independent_audit",
    }
    projection = _project(stale_graph)
    assert "receipt-a" in output_record_payloads_view(projection)
    assert "receipt-b" in output_record_payloads_view(projection)

    passed_b_events = _exact_final_gate_candidate_events(
        "b",
        start=retire_start + len(retired_a),
        acceptance_status="passed",
    )
    corrected = _apply(
        [*plan_events, *candidate_a_events, *retired_a, *passed_b_events],
        "evaluate_final_gate",
        {"node_id": "gate-b"},
    )
    assert corrected[0].payload["value"] == {"status": "passed", "blockers": []}


def test_lifecycle_complete_rejected_when_final_gate_has_no_completion_decision() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "gate-final", "kind": "final_gate", "state": "completed"},
            1,
        ),
    ]

    output = _apply(events, "complete")

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload["blockers"] == [
        {
            "kind": "missing_completion_decision",
            "reason": "final gate has not produced a completion_decision",
            "node_id": "gate-final",
            "state": "completed",
        }
    ]


def test_record_requirement_revision_command_emits_replayable_policy_event() -> None:
    output = _apply(
        [],
        "record_requirement_revision",
        {
            "requirement_id": "R-1",
            "version_id": "R-1.v1",
            "classification": "semantic",
        },
    )

    assert [event.event_type for event in output] == ["requirement_revision_recorded"]
    assert project_requirement_freshness_facts(output) == [
        {
            "requirement_id": "R-1",
            "active_version_id": "R-1.v1",
            "revision_classification": "semantic",
            "requires_authority": True,
            "authority_required_reason": "semantic",
            "fresh_support_ids": [],
            "stale_support_ids": [],
            "unsupported": True,
        }
    ]


def test_record_support_evidence_command_uses_active_requirement_version() -> None:
    events = _apply(
        [],
        "record_requirement_revision",
        {
            "requirement_id": "R-1",
            "version_id": "R-1.v1",
            "classification": "initial",
        },
    )

    output = _apply(
        events,
        "record_support_evidence",
        {
            "support_id": "S-1",
            "evidence_id": "E-1",
            "requirement_id": "R-1",
        },
    )

    assert [event.event_type for event in output] == ["support_evidence_recorded"]
    assert output[0].payload["requirement_version_id"] == "R-1.v1"
    assert project_requirement_freshness_facts([*events, *output])[0]["unsupported"] is False


def test_record_support_evidence_rejects_unknown_active_requirement_version() -> None:
    output = _apply(
        [],
        "record_support_evidence",
        {
            "support_id": "S-1",
            "evidence_id": "E-1",
            "requirement_id": "R-1",
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload["command_type"] == "record_support_evidence"
    assert output[0].payload["reason"] == "unknown active requirement version: R-1"


def test_callback_accept_emits_boundary_events() -> None:
    output = _apply(_active_lease_events(), "submit_callback", _callback_payload())

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]
    candidate_record = output[2].payload
    assert candidate_record["file_state_record_id"] == "file-state-1"
    assert candidate_record["file_state_record_ids"] == ["file-state-1"]
    assert candidate_record["value"]["file_state_record_ids"] == ["file-state-1"]
    assert candidate_record["provenance"]["file_state_record_ids"] == ["file-state-1"]
    callback_audit = output[0].payload
    assert "payload" not in callback_audit
    assert callback_audit["payload_hash"].startswith("sha256:")
    assert callback_audit["payload_size_bytes"] > 0
    assert callback_audit["record_ids"] == ["candidate-1", "file-state-1"]
    file_state = output[1].payload
    assert "paths" in file_state
    assert not {
        "tracked",
        "untracked",
        "ignored",
        "external",
        "classifications",
        "residue",
        "rejected_paths",
    }.intersection(file_state)


def test_callback_rejects_candidate_file_state_citation_mismatch() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "file_state_record_ids": ["file-state-other"],
                        "value": {"summary": "done"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                    },
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "file_state_record_ids does not match bound records" in output[0].payload["reason"]


def test_callback_rejects_malformed_candidate_record() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {},
                    }
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "candidate record at index 0 is invalid" in output[0].payload["reason"]
    assert "Field required" in output[0].payload["reason"]


def test_callback_rejection_redacts_nested_record_input() -> None:
    secret = "sk-callback-nested-secret"
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "record_type": "candidate",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "candidate_id": "candidate-1",
                        "value": {"summary": {"secret": secret}},
                    }
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    reason = output[0].payload["reason"]
    assert secret not in reason
    assert "invalid_candidate_record" in reason
    assert "payload [string_type]" in reason
    assert "string_type" in reason
    assert len(reason) <= 1_000


def test_callback_rejection_redacts_nested_unknown_key_and_value() -> None:
    secret_key = "sk_nested_callback_secret_key"
    secret_value = "sk-callback-unknown-value"
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "record_type": "candidate",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "candidate_id": "candidate-1",
                        "value": {"summary": "done", secret_key: secret_value},
                    }
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    reason = output[0].payload["reason"]
    assert secret_key not in reason
    assert secret_value not in reason
    assert "invalid_candidate_record" in reason
    assert "payload [extra_forbidden]" in reason


def test_callback_accepts_analysis_summary_record() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "record_type": "candidate",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "candidate_id": "candidate-1",
                        "value": {"summary": "done"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                    },
                    {
                        "record_id": "summary-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "record_type": "analysis_summary",
                        "port": "analysis_summary",
                        "schema": "AnalysisSummary",
                        "value": {
                            "summary": "Build output summarized.",
                            "source_record_ids": ["candidate-1"],
                            "lossy": True,
                            "omitted_details": ["full diff omitted"],
                        },
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]
    assert output[3].payload["record_type"] == "analysis_summary"
    assert output[3].payload["value"]["source_record_ids"] == ["candidate-1"]


def test_callback_rejects_malformed_analysis_summary_record_atomically() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "record_type": "candidate",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "candidate_id": "candidate-1",
                        "value": {"summary": "done"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                    },
                    {
                        "record_id": "summary-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "analysis_summary",
                        "schema": "AnalysisSummary",
                        "value": {
                            "source_record_ids": ["candidate-1"],
                            "lossy": True,
                            "omitted_details": [],
                        },
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "analysis_summary record at index 2 is invalid" in output[0].payload["reason"]


def test_callback_accepts_graph_patch_proposal_record() -> None:
    output = _apply(
        _planner_active_lease_events(),
        "submit_callback",
        _callback_payload(
            node_id="planner-1",
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "proposal-1",
                        "record_kind": "output",
                        "record_type": "graph_patch_proposal",
                        "producer_node_id": "planner-1",
                        "port": "graph_patch_proposal",
                        "schema": "GraphPatch",
                        "value": {
                            "patch_id": "patch-1",
                            "proposed_by_node_id": "planner-1",
                            "base_graph_position": 3,
                            "ops": [
                                {
                                    "op": "create_node",
                                    "node": {
                                        "node_id": "worker-1",
                                        "kind": "worker",
                                        "role": "builder",
                                    },
                                }
                            ],
                            "expected_downstream_effects": ["creates worker-1"],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]
    assert output[1].payload["record_type"] == "graph_patch_proposal"
    assert output[1].payload["value"]["patch_id"] == "patch-1"


def test_callback_rejects_malformed_graph_patch_proposal_record_atomically() -> None:
    output = _apply(
        _planner_active_lease_events(),
        "submit_callback",
        _callback_payload(
            node_id="planner-1",
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "proposal-1",
                        "record_kind": "output",
                        "producer_node_id": "planner-1",
                        "port": "graph_patch_proposal",
                        "schema": "GraphPatch",
                        "value": {
                            "patch_id": "patch-1",
                            "proposed_by_node_id": "planner-1",
                            "base_graph_position": 3,
                            "ops": [],
                            "macro_invocations": [],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "graph_patch_proposal record at index 0 is invalid" in output[0].payload["reason"]


def test_callback_before_acknowledge_start_rejected_and_leaves_lease_intact() -> None:
    events = _leased_lease_events()

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(payload={"payload_hash": "hash-a"}),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == "node not running: leased"

    projected = _project([*events, *output])
    assert node_state(projected, "worker-1") == "leased"
    assert leases_view(projected)["lease-1"].state == "active"


def test_callback_claiming_non_mutating_cannot_complete_leased_node() -> None:
    """is_mutating=False is not trusted: completion is derived as a mutation."""
    events = _leased_lease_events()

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(is_mutating=False),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == "node not running: leased"

    projected = _project([*events, *output])
    assert node_state(projected, "worker-1") == "leased"
    assert leases_view(projected)["lease-1"].state == "active"


def test_schedule_tick_defers_node_without_base_snapshot() -> None:
    """The kernel never fabricates a base snapshot identity (no 'S0' fallback)."""
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "ready"}, 1),
    ]

    output = _apply(events, "schedule_tick", {})

    assert not any(event.event_type == "lease_granted" for event in output)
    assert any(
        event.event_type == "node_deferred"
        and event.payload == {"node_id": "worker-1", "reason": "missing_base_snapshot"}
        for event in output
    )


def test_schedule_tick_snapshot_ineligible_writer_does_not_block_runnable_writer() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "writer-without-accepted-snapshot",
                "kind": "worker",
                "state": "ready",
                "base_snapshot_selection": "latest_accepted",
                "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["."]}],
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "runnable-writer",
                "kind": "worker",
                "state": "ready",
                "base_snapshot_selection": "run_baseline",
                "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["."]}],
            },
            2,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert any(
        event.event_type == "node_deferred"
        and event.payload
        == {
            "node_id": "writer-without-accepted-snapshot",
            "reason": "missing_latest_accepted_snapshot",
        }
        for event in output
    )
    assert any(
        event.event_type == "lease_granted"
        and event.payload["node_id"] == "runnable-writer"
        and event.payload["base_snapshot_id"] == "S0"
        for event in output
    )
    assert not any(
        event.event_type == "node_deferred"
        and event.payload.get("node_id") == "runnable-writer"
        and str(event.payload.get("reason", "")).startswith("resource_conflict")
        for event in output
    )


def test_schedule_tick_fails_node_when_active_lease_expires_without_callback() -> None:
    clock = FakeClock()
    expired_at = clock.now() - timedelta(seconds=1)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "verifier-1", "kind": "verifier", "state": "running"}, 1
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
                "base_snapshot_id": "S0",
                "expires_at": expired_at.isoformat(),
                "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["docs/out.md"]}],
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-2",
                "kind": "worker",
                "state": "ready",
                "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["docs/out.md"]}],
            },
            3,
        ),
    ]

    output = apply_command(
        _project(events),
        events,
        "schedule_tick",
        {"base_snapshot_id": "S0"},
        _default_context(events, "schedule_tick"),
        clock,
        SequentialIdGenerator(),
    )

    assert [event.event_type for event in output[:3]] == [
        "lease_expired",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert [event.event_type for event in output[:4]] == [
        "lease_expired",
        "output_record_accepted",
        "node_state_changed",
        "node_ready",
    ]
    assert output[0].payload == {
        "lease_id": "lease-1",
        "node_id": "verifier-1",
        "generation": 1,
        "execution_id": "exec-1",
        "expires_at": expired_at.isoformat(),
        "reason": "lease_expired_without_callback",
    }
    assert output[1].payload["record_type"] == "failure_record"
    assert output[1].payload["value"] == {
        "failed_node_id": "verifier-1",
        "phase": "runtime",
        "failure_class": "infrastructure_failure",
        "error_class": "lease_expired_without_callback",
        "retryable": False,
        "lease_id": "lease-1",
        "execution_id": "exec-1",
        "lease_generation": 1,
        "reason": "lease_expired_without_callback",
        "expires_at": expired_at.isoformat(),
    }
    assert output[2].payload == {
        "node_id": "verifier-1",
        "new_state": "failed",
        "trigger": "lease_expired_without_callback",
        "reason": "lease_expired_without_callback",
    }
    assert any(
        event.event_type == "lease_granted" and event.payload["node_id"] == "worker-2"
        for event in output
    )

    projected = _project([*events, *output])
    assert leases_view(projected)["lease-1"].state == "expired"
    assert node_state(projected, "verifier-1") == "failed"


def test_schedule_tick_expired_lease_failure_record_carries_infrastructure_failure_class() -> None:
    clock = FakeClock()
    expired_at = clock.now() - timedelta(seconds=1)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "verifier-1", "kind": "verifier", "state": "running"}, 1
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
                "base_snapshot_id": "S0",
                "expires_at": expired_at.isoformat(),
                "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["docs/out.md"]}],
            },
            2,
        ),
    ]

    output = apply_command(
        _project(events),
        events,
        "schedule_tick",
        {"base_snapshot_id": "S0"},
        _default_context(events, "schedule_tick"),
        clock,
        SequentialIdGenerator(),
    )

    failure_events = [
        event
        for event in output
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "failure_record"
    ]
    assert len(failure_events) == 1
    assert failure_events[0].payload["value"]["failure_class"] == "infrastructure_failure"
    assert failure_events[0].payload["value"]["error_class"] == "lease_expired_without_callback"


def test_callback_after_acknowledge_start_accepts_boundary() -> None:
    events = _leased_lease_events()
    start_output = _apply(
        events,
        "acknowledge_start",
        {
            "node_id": "worker-1",
            "lease_id": "lease-1",
            "lease_generation": 1,
            "execution_id": "exec-1",
        },
    )

    output = _apply([*events, *start_output], "submit_callback", _callback_payload())

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]


def test_late_callback_after_uncontested_lease_expiry_is_accepted() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "lease_expired",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
                "reason": "lease_expired_without_callback",
            },
            3,
        ),
        _event(
            "node_state_changed",
            {
                "node_id": "worker-1",
                "new_state": "failed",
                "trigger": "lease_expired_without_callback",
                "reason": "lease_expired_without_callback",
            },
            4,
        ),
    ]

    output = _apply(events, "submit_callback", _callback_payload())

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]
    assert output[0].payload["reason"] == "accepted_late_expired_lease"


def test_callback_rejects_completion_without_required_output_record() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-empty",
                "output_records": [],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "node completion missing required output record ports: candidate, file_state"
    )


def test_callback_recognizes_concrete_required_port_absent_from_static_contract() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "role": "discovery",
                "state": "running",
                "outputs": [
                    {
                        "port": "failure_record",
                        "schema": "FailureRecord",
                        "required": True,
                    }
                ],
            },
            1,
        ),
        _event(
            "lease_granted",
            {"node_id": "worker-1", "lease_id": "lease-1", "generation": 1},
            2,
        ),
    ]
    failure_record = {
        "record_id": "failure-1",
        "record_kind": "graph_record",
        "record_type": "failure_record",
        "producer_node_id": "worker-1",
        "port": "failure_record",
        "schema": "FailureRecord",
        "value": {
            "failed_node_id": "worker-1",
            "phase": "runtime",
            "error_class": "adversarial_test",
            "retryable": False,
        },
    }

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            observed_graph_position=2,
            payload={"payload_hash": "hash-failure", "output_records": [failure_record]},
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "node_state_changed",
        "lease_released",
    ]


def test_semantic_concrete_outputs_do_not_fall_back_to_generic_worker_ports() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "role": "discovery",
                "state": "running",
                "outputs": [
                    {
                        "port": "semantic_artifact",
                        "schema": "SemanticArtifact",
                        "required": True,
                    }
                ],
            },
            1,
        ),
        _event(
            "lease_granted",
            {"node_id": "worker-1", "lease_id": "lease-1", "generation": 1},
            2,
        ),
    ]
    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            observed_graph_position=2,
            payload={
                "payload_hash": "hash-artifact",
                "output_records": [
                    {
                        "record_id": "artifact-reference-1",
                        "record_kind": "graph_record",
                        "record_type": "artifact_reference",
                        "producer_node_id": "worker-1",
                        "port": "artifact_reference",
                        "schema": "ArtifactReference",
                        "value": {
                            "artifact_id": "docs/out.txt",
                            "artifact_type": "run_output",
                            "uri": "docs/out.txt",
                            "summary": "submitted artifact",
                            "source_record_ids": [],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "output record at index 0 uses unknown output port: artifact_reference"
    )


def test_callback_accepts_output_records_and_binds_downstream_inputs() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "node_created", {"node_id": "verifier-1", "kind": "verifier", "state": "planned"}, 3
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-candidate",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "required": True,
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "done"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "input_bound",
        "node_state_changed",
        "lease_released",
    ]
    assert output[3].payload == {
        "edge_id": "edge-candidate",
        "to_node_id": "verifier-1",
        "to_port": "candidate_under_test",
        "record_ids": ["candidate-1"],
        "bound_at_position": 0,
    }

    projected = _project([*events, *output])
    schedule_output = apply_command(
        projected,
        [*events, *output],
        "schedule_tick",
        {"base_snapshot_id": "S0"},
        _default_context([*events, *output], "schedule_tick"),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert any(
        event.event_type == "lease_granted" and event.payload["node_id"] == "verifier-1"
        for event in schedule_output
    )


def test_callback_accepts_artifact_reference_output_record() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-artifact",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "done"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                    },
                    {
                        "record_id": "artifact-reference-1",
                        "record_kind": "graph_record",
                        "record_type": "artifact_reference",
                        "producer_node_id": "worker-1",
                        "port": "artifact_reference",
                        "schema": "ArtifactReference",
                        "value": {
                            "artifact_id": "docs/out.txt",
                            "artifact_type": "run_output",
                            "uri": "docs/out.txt",
                            "summary": "submitted artifact",
                            "source_record_ids": ["candidate-1"],
                        },
                    },
                ],
            },
            payload_hash="hash-artifact",
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]
    assert output[3].payload["record_type"] == "artifact_reference"
    assert output[3].payload["port"] == "artifact_reference"
    assert output[3].payload["value"]["uri"] == "docs/out.txt"


def test_callback_binds_first_record_only_for_one_cardinality_input() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "node_created", {"node_id": "verifier-1", "kind": "verifier", "state": "planned"}, 3
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-candidate",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "required": True,
            },
            4,
        ),
    ]

    first_output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload_hash="hash-first",
            idempotency_key="key-first",
            payload={
                "payload_hash": "hash-first",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "first"},
                    }
                ],
            },
            complete_node=False,
        ),
    )
    second_output = _apply(
        [*events, *first_output],
        "submit_callback",
        _callback_payload(
            payload_hash="hash-second",
            idempotency_key="key-second",
            payload={
                "payload_hash": "hash-second",
                "output_records": [
                    {
                        "record_id": "candidate-2",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "second"},
                    }
                ],
            },
            complete_node=False,
        ),
    )

    assert "input_bound" not in [event.event_type for event in second_output]
    projected = _project([*events, *first_output, *second_output])
    binding = input_binding_for_port(projected, "verifier-1", "candidate_under_test")
    assert binding is not None
    assert binding.binding_policy == "bind_first"
    assert binding.record_ids == ["candidate-1"]


def test_callback_accumulates_records_for_many_cardinality_input() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "node_created",
            {"node_id": "summarizer-1", "kind": "summarizer", "state": "planned"},
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-source-records",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "summarizer-1",
                "to_port": "source_records",
                "required": True,
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload_hash="hash-many",
            idempotency_key="key-many",
            payload={
                "payload_hash": "hash-many",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "first"},
                    },
                    {
                        "record_id": "candidate-2",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "second"},
                    },
                ],
            },
            complete_node=False,
        ),
    )

    assert [event.event_type for event in output].count("input_bound") == 2
    projected = _project([*events, *output])
    binding = input_binding_for_port(projected, "summarizer-1", "source_records")
    assert binding is not None
    assert binding.binding_policy == "bind_all"
    assert binding.record_ids == ["candidate-1", "candidate-2"]


def test_callback_rebinds_superseding_record_when_policy_allows() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "node_created",
            {"node_id": "planner-1", "kind": "planner", "role": "planner", "state": "planned"},
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-file-state",
                "from_node_id": "worker-1",
                "from_port": "file_state",
                "to_node_id": "planner-1",
                "to_port": "accepted_file_state",
                "required": True,
                "binding_policy": "rebind_on_superseding",
            },
            4,
        ),
    ]

    first_output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload_hash="hash-file-state-1",
            idempotency_key="key-file-state-1",
            payload={
                "payload_hash": "hash-file-state-1",
                "output_records": [
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                    }
                ],
            },
            complete_node=False,
        ),
    )
    second_output = _apply(
        [*events, *first_output],
        "submit_callback",
        _callback_payload(
            payload_hash="hash-file-state-2",
            idempotency_key="key-file-state-2",
            payload={
                "payload_hash": "hash-file-state-2",
                "output_records": [
                    {
                        "record_id": "file-state-2",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-2",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                        "supersedes_record_id": "file-state-1",
                    }
                ],
            },
            complete_node=False,
        ),
    )

    projected = _project([*events, *first_output, *second_output])
    binding = input_binding_for_port(projected, "planner-1", "accepted_file_state")
    assert binding is not None
    assert binding.binding_policy == "rebind_on_superseding"
    assert binding.record_ids == ["file-state-2"]


def test_callback_accepts_gap_analysis_output_and_binds_classified_gap() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "node_created",
            {"node_id": "worker-2", "kind": "worker", "role": "fixer", "state": "planned"},
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-gap-classification",
                "from_node_id": "worker-1",
                "from_port": "gap_classification",
                "to_node_id": "worker-2",
                "to_port": "classified_gap",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "gap_classification",
                    "schema": "GapClassification",
                },
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-gap",
                "output_records": [
                    {
                        "record_id": "gap-classification-1",
                        "record_kind": "output",
                        "record_type": "classified_gap",
                        "producer_node_id": "worker-1",
                        "port": "gap_classification",
                        "schema": "GapClassification",
                        "value": {
                            "milestone_kind": "gap_analysis",
                            "classification": "corrective_work_required",
                            "source": "test",
                            "task_region_id": "task-1",
                            "attempt_number": 0,
                        },
                    }
                ],
            },
            complete_node=False,
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "output_record_accepted",
        "input_bound",
    ]
    assert output[2].payload == {
        "edge_id": "edge-gap-classification",
        "to_node_id": "worker-2",
        "to_port": "classified_gap",
        "record_ids": ["gap-classification-1"],
        "bound_at_position": 0,
    }


def test_callback_accepts_classified_gap_port_and_binds_classified_gap() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "node_created",
            {"node_id": "worker-2", "kind": "worker", "role": "fixer", "state": "planned"},
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-classified-gap",
                "from_node_id": "worker-1",
                "from_port": "classified_gap",
                "to_node_id": "worker-2",
                "to_port": "classified_gap",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "gap_classification",
                    "schema": "GapClassification",
                },
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-gap",
                "output_records": [
                    {
                        "record_id": "classified-gap-1",
                        "record_kind": "output",
                        "record_type": "classified_gap",
                        "producer_node_id": "worker-1",
                        "port": "classified_gap",
                        "schema": "GapClassification",
                        "value": {
                            "milestone_kind": "gap_analysis",
                            "classification": "corrective_work_required",
                            "source": "test",
                            "task_region_id": "task-1",
                            "attempt_number": 0,
                        },
                    }
                ],
            },
            complete_node=False,
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "output_record_accepted",
        "input_bound",
    ]
    assert output[2].payload == {
        "edge_id": "edge-classified-gap",
        "to_node_id": "worker-2",
        "to_port": "classified_gap",
        "record_ids": ["classified-gap-1"],
        "bound_at_position": 0,
    }


def test_callback_value_selector_blocks_no_gap_from_corrective_worker() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "node_created",
            {"node_id": "worker-2", "kind": "worker", "role": "fixer", "state": "planned"},
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-classified-gap",
                "from_node_id": "worker-1",
                "from_port": "classified_gap",
                "to_node_id": "worker-2",
                "to_port": "classified_gap",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "gap_classification",
                    "schema": "GapClassification",
                    "classification": "corrective_work_required",
                },
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-gap",
                "output_records": [
                    {
                        "record_id": "classified-gap-1",
                        "record_kind": "output",
                        "record_type": "classified_gap",
                        "producer_node_id": "worker-1",
                        "port": "classified_gap",
                        "schema": "GapClassification",
                        "value": {
                            "milestone_kind": "gap_analysis",
                            "classification": "no_gap",
                            "source": "accepted_gap_planner_no_op_patch",
                            "task_region_id": "region-1",
                            "attempt_number": 0,
                        },
                    }
                ],
            },
            complete_node=False,
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "output_record_accepted",
    ]


def test_patch_create_edge_backfills_existing_verification_record() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "planner-gap",
                "kind": "planner",
                "role": "gap_planner",
                "state": "running",
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "planned",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-1",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-1",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-1",
                "outcome": "passed",
                "value": {"outcome": "passed", "grades": []},
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "patch-late-edge",
            "base_graph_position": 2,
            "ops": [
                {
                    "op": "create_edge",
                    "edge_id": "edge-verifier-final",
                    "from_node_id": "verifier-1",
                    "from_port": "verification_report",
                    "to_node_id": "check-final",
                    "to_port": "verification_evidence",
                    "required": True,
                    "accepted_record_selector": {
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == [
        "graph_patch_accepted",
        "edge_created",
        "input_bound",
    ]
    assert output[2].payload == {
        "edge_id": "edge-verifier-final",
        "to_node_id": "check-final",
        "to_port": "verification_evidence",
        "record_ids": ["verification-1"],
        "bound_at_position": 0,
        "trigger": "edge_backfill",
    }


def test_verifier_callback_accepts_verification_record_for_bound_candidate() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "task-1",
                "attempt_number": 1,
                "candidate_id": "candidate-1",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "task_region_id": "task-1",
                "attempt_number": 1,
                "value": {"summary": "candidate under test"},
            },
            2,
        ),
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "candidate_id": "candidate-1",
                "task_region_id": "task-1",
                "snapshot_id": "snapshot-1",
                "base_snapshot_id": "S0",
                "verdict": "captured",
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "state": "running",
                "task_region_id": "task-1",
                "candidate_id": "candidate-1",
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-gap",
                "kind": "planner",
                "role": "gap_planner",
                "state": "planned",
                "task_region_id": "task-1",
            },
            5,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            6,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "file_state",
                "record_ids": ["file-state-1"],
            },
            7,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-verifier-gap",
                "from_node_id": "verifier-1",
                "from_port": "verification_report",
                "to_node_id": "planner-gap",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            },
            8,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            9,
        ),
    ]

    events = _with_routine_requirement(events, "R-1")
    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-key",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [
                                {
                                    "requirement_id": "R-1",
                                    "grade": "A",
                                    "reason": "candidate satisfies requirement",
                                }
                            ],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "output_record_accepted",
        "verification_passed",
        "input_bound",
        "node_state_changed",
        "lease_released",
    ]
    accepted_record = output[1].payload
    assert accepted_record["outcome"] == "passed"
    assert accepted_record["value"]["outcome"] == "passed"
    assert accepted_record["candidate_record_id"] == "candidate-1"
    assert accepted_record["candidate_record_ids"] == ["candidate-1"]
    assert accepted_record["file_state_record_ids"] == ["file-state-1"]
    assert accepted_record["evaluated_record_ids"] == ["candidate-1", "file-state-1"]
    assert accepted_record["provenance"]["evaluated_record_ids"] == [
        "candidate-1",
        "file-state-1",
    ]
    assert accepted_record["evidence"]["file_state_record_ids"] == ["file-state-1"]
    assert output[2].payload["candidate_id"] == "candidate-1"
    assert output[2].payload["outcome"] == "passed"
    assert output[2].payload["evidence"][0]["evaluated_record_ids"] == [
        "candidate-1",
        "file-state-1",
    ]
    assert output[3].payload == {
        "edge_id": "edge-verifier-gap",
        "to_node_id": "planner-gap",
        "to_port": "verification_evidence",
        "record_ids": ["verification-1"],
        "bound_at_position": 0,
    }

    projected = _project([*events, *output])
    schedule_output = apply_command(
        projected,
        [*events, *output],
        "schedule_tick",
        {"base_snapshot_id": "S0"},
        _default_context([*events, *output], "schedule_tick"),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert any(
        event.event_type == "lease_granted" and event.payload["node_id"] == "planner-gap"
        for event in schedule_output
    )


def test_final_audit_callback_accepts_candidate_cited_by_bound_batch_report() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "value": {"summary": "candidate under final audit"},
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-1",
                "record_kind": "check_result",
                "record_type": "check_result",
                "producer_node_id": "check-1-node",
                "port": "check_result",
                "schema": "CheckResult",
                "candidate_id": "candidate-1",
                "value": {"status": "passed", "classification": "passed"},
            },
            2,
        ),
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "record_kind": "file_state",
                "producer_node_id": "worker-1",
                "port": "file_state",
                "schema": "FileStateRecord",
                "candidate_id": "candidate-1",
                "snapshot_id": "snapshot-1",
                "base_snapshot_id": "S0",
                "verdict": "captured",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-batch-1",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-batch-1",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-1",
                "candidate_record_ids": ["candidate-1"],
                "file_state_record_ids": ["file-state-1"],
                "outcome": "passed",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "R-1", "grade": "A"}],
                },
                "evaluated_record_ids": [
                    "check-1",
                    "requirement-R-1",
                    "file-state-1",
                    "candidate-1",
                ],
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "final-audit",
                "kind": "verifier",
                "role": "verifier",
                "state": "running",
                "semantic_stage": "final_audit",
                "task_region_id": "final-region",
            },
            5,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "final-audit",
                "to_port": "verification_report_batch_1",
                "record_ids": ["verification-batch-1"],
            },
            6,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "final-audit",
                "lease_id": "lease-final-audit",
                "generation": 1,
                "execution_id": "exec-final-audit",
                "base_snapshot_id": "S0",
            },
            7,
        ),
    ]
    events = _with_routine_requirement(events, "R-1")

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="final-audit",
            lease_id="lease-final-audit",
            execution_id="exec-final-audit",
            idempotency_key="final-audit-key",
            payload={
                "payload_hash": "hash-final-audit",
                "output_records": [
                    {
                        "record_id": "verification-final-audit",
                        "record_kind": "verification",
                        "producer_node_id": "final-audit",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "evaluated_record_ids": [
                            "verification-batch-1",
                            "check-1",
                            "requirement-R-1",
                            "file-state-1",
                            "candidate-1",
                        ],
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [
                                {
                                    "requirement_id": "R-1",
                                    "grade": "A",
                                    "reason": "bound batch evidence proves the candidate",
                                }
                            ],
                        },
                    }
                ],
            },
        ),
    )

    assert output[0].event_type == "callback_accepted"
    assert output[1].event_type == "output_record_accepted"
    assert output[1].payload["candidate_id"] == "candidate-1"


def test_verifier_callback_rejects_grade_for_unrepresented_requirement_before_acceptance() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "requirement-known",
                "kind": "requirement",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "requirement-known",
                "record_kind": "graph_record",
                "record_type": "requirement_record",
                "producer_node_id": "requirement-known",
                "port": "requirement",
                "schema": "RequirementRecord",
                "value": {
                    "id": "known-requirement",
                    "text": "Known requirement",
                    "source": "routine",
                },
            },
            2,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "value": {"summary": "candidate under test"},
            },
            3,
        ),
        _event(
            "node_created",
            {"node_id": "verifier-1", "kind": "verifier", "state": "running"},
            4,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            5,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            6,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-unknown-requirement",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [{"requirement_id": "missing-requirement", "grade": "A"}],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "verification record at index 0 grades unrepresented requirement: missing-requirement"
    )


def test_verifier_callback_rejects_verification_record_with_status_key() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "completed"}, 1),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "value": {"summary": "candidate under test"},
            },
            2,
        ),
        _event(
            "node_created", {"node_id": "verifier-1", "kind": "verifier", "state": "running"}, 3
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            4,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            5,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-key",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "status": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [{"requirement_id": "R-1", "grade": "A"}],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "verification record at index 0 is invalid" in output[0].payload["reason"]
    assert "payload [extra_forbidden]" in output[0].payload["reason"]


def test_verifier_callback_failed_output_has_explicit_failed_outcome() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "completed"}, 1),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "value": {"summary": "candidate"},
            },
            2,
        ),
        _event(
            "node_created",
            {"node_id": "verifier-1", "kind": "verifier", "role": "verifier", "state": "running"},
            3,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            4,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            5,
        ),
    ]

    events = _with_routine_requirement(events, "R-1")
    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-failed",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "failed",
                        "value": {
                            "outcome": "failed",
                            "grades": [
                                {
                                    "requirement_id": "R-1",
                                    "grade": "C",
                                    "reason": "missing regression evidence",
                                }
                            ],
                        },
                    }
                ],
            },
        ),
    )

    accepted_record = next(
        event.payload for event in output if event.event_type == "output_record_accepted"
    )
    failed_event = next(
        event.payload for event in output if event.event_type == "verification_failed"
    )
    assert accepted_record["outcome"] == "failed"
    assert accepted_record["value"]["outcome"] == "failed"
    assert accepted_record["value"]["grades"][0]["reason"] == "missing regression evidence"
    assert failed_event["outcome"] == "failed"


def test_verifier_callback_accepts_empty_grades_for_empty_rubric() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "completed"}, 1),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {"summary": "done"},
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "role": "verifier",
                "state": "running",
                "candidate_id": "candidate-1",
            },
            3,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            4,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            5,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-empty-grades",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "value": {"outcome": "passed", "grades": []},
                    }
                ],
            },
        ),
    )

    event_types = [event.event_type for event in output]
    assert "callback_rejected_conflict" not in event_types
    assert "callback_accepted" in event_types
    assert "verification_passed" in event_types

    required_output = _apply(
        _with_routine_requirement(events, "req-1"),
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-missing-required-grades",
            payload={
                "payload_hash": "hash-required",
                "output_records": [
                    {
                        "record_id": "verification-required",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "value": {"outcome": "passed", "grades": []},
                    }
                ],
            },
        ),
    )
    assert [event.event_type for event in required_output] == ["callback_rejected_conflict"]
    assert required_output[0].payload["reason"] == ("verification record at index 0 missing grades")


def test_verifier_callback_rejects_stale_status_with_outcome() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {"summary": "done"},
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "role": "verifier",
                "state": "running",
                "candidate_id": "candidate-1",
            },
            2,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            3,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-status",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "status": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [{"requirement_id": "R-1", "grade": "A"}],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "payload [extra_forbidden]" in output[0].payload["reason"]


def test_verifier_callback_rejects_report_shaped_output_with_value_status() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {"summary": "done"},
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "role": "verifier",
                "state": "running",
                "candidate_id": "candidate-1",
            },
            2,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            3,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-output-status",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "output",
                        "record_type": "verification_report",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "status": "passed",
                            "grades": [{"requirement_id": "R-1", "grade": "A"}],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "payload [extra_forbidden]" in output[0].payload["reason"]


def test_verifier_callback_canonicalizes_result_port_for_final_invariant_binding() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-corrective",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "corrective_work_region",
                "attempt_number": 2,
                "candidate_id": "candidate-fix",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-fix",
                "record_kind": "output",
                "producer_node_id": "worker-corrective",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-fix",
                "task_region_id": "corrective_work_region",
                "attempt_number": 2,
                "value": {"summary": "candidate under test"},
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-corrective",
                "kind": "verifier",
                "state": "running",
                "task_region_id": "corrective_work_region",
                "candidate_id": "candidate-fix",
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "planned",
                "task_region_id": "corrective_work_region",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            4,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-corrective",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-fix"],
            },
            5,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-corrective-verifier-final",
                "from_node_id": "verifier-corrective",
                "from_port": "verification_report",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "any_of",
                    "selectors": [
                        {
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                        },
                        {"record_type": "check_result", "schema": "CheckResult"},
                    ],
                },
            },
            6,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-corrective",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            7,
        ),
    ]

    events = _with_routine_requirement(events, "R-1")
    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-corrective",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-key",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-fix",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-corrective",
                        "port": "verification_result",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-fix",
                        "verdict": "pass",
                        "value": {
                            "grades": [
                                {
                                    "requirement_id": "R-1",
                                    "grade": "A",
                                    "reason": "candidate satisfies requirement",
                                }
                            ]
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "output_record_accepted",
        "verification_passed",
        "input_bound",
        "node_state_changed",
        "lease_released",
    ]
    assert output[1].payload["port"] == "verification_report"
    assert output[1].payload["outcome"] == "passed"
    assert output[1].payload["value"]["outcome"] == "passed"
    assert "verdict" not in output[1].payload
    assert output[3].payload == {
        "edge_id": "edge-corrective-verifier-final",
        "to_node_id": "check-final",
        "to_port": "verification_evidence",
        "record_ids": ["verification-fix"],
        "bound_at_position": 0,
    }

    projected = _project([*events, *output])
    schedule_output = apply_command(
        projected,
        [*events, *output],
        "schedule_tick",
        {"base_snapshot_id": "S0"},
        _default_context([*events, *output], "schedule_tick"),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert any(
        event.event_type == "lease_granted" and event.payload["node_id"] == "check-final"
        for event in schedule_output
    )


def test_verifier_callback_rejects_unbound_verification_candidate() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "state": "running",
                "task_region_id": "task-1",
            },
            1,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            2,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            3,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-key",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "other-candidate",
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [{"requirement_id": "R-1", "grade": "A"}],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "not bound" in output[0].payload["reason"]


def test_verifier_callback_rejects_mismatched_candidate_record_citation() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "state": "running",
                "task_region_id": "task-1",
            },
            1,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            2,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-v",
                "generation": 1,
                "execution_id": "exec-v",
                "base_snapshot_id": "S0",
            },
            3,
        ),
    ]

    events = _with_routine_requirement(events, "R-1")
    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            lease_id="lease-v",
            execution_id="exec-v",
            idempotency_key="verify-key",
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "candidate_record_ids": ["candidate-other"],
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [
                                {
                                    "requirement_id": "R-1",
                                    "grade": "A",
                                    "reason": "candidate satisfies requirement",
                                }
                            ],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "candidate_record_ids does not match bound records" in output[0].payload["reason"]


def test_check_result_rejects_mismatched_evaluated_record_citation() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "check-1",
                "kind": "check",
                "state": "running",
                "task_region_id": "task-1",
            },
            1,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            2,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-1",
                "to_port": "file_state",
                "record_ids": ["file-state-1"],
            },
            3,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "check-1",
                "lease_id": "lease-c",
                "generation": 1,
                "execution_id": "exec-c",
                "base_snapshot_id": "S0",
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="check-1",
            lease_id="lease-c",
            execution_id="exec-c",
            idempotency_key="check-key",
            payload={
                "payload_hash": "hash-c",
                "output_records": [
                    {
                        "record_id": "check-1-result",
                        "record_kind": "output",
                        "record_type": "check_result",
                        "producer_node_id": "check-1",
                        "port": "check_result",
                        "schema": "CheckResult",
                        "candidate_id": "candidate-1",
                        "task_region_id": "task-1",
                        "value": {
                            "status": "passed",
                            "classification": "passed",
                            "command_id": "unit-check",
                            "exit_code": 0,
                            "duration_ms": 1,
                            "evaluated_record_ids": ["candidate-other"],
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "value.evaluated_record_ids does not match bound records" in output[0].payload["reason"]


def test_callback_rejects_malformed_check_result_record() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "check-1",
                "kind": "check",
                "state": "running",
                "task_region_id": "task-1",
            },
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "check-1",
                "lease_id": "lease-c",
                "generation": 1,
                "execution_id": "exec-c",
                "base_snapshot_id": "S0",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="check-1",
            lease_id="lease-c",
            execution_id="exec-c",
            idempotency_key="check-key",
            payload={
                "payload_hash": "hash-c",
                "output_records": [
                    {
                        "record_id": "check-1-result",
                        "record_kind": "output",
                        "record_type": "check_result",
                        "producer_node_id": "check-1",
                        "port": "check_result",
                        "schema": "CheckResult",
                        "candidate_id": "candidate-1",
                        "task_region_id": "task-1",
                        "attempt_number": 1,
                        "value": {
                            "status": "unknown",
                            "classification": "failed",
                            "command_id": "unit-check",
                            "command_binding": None,
                            "command_text": "unit check",
                            "command": {"id": "unit-check", "argv": ["false"]},
                            "worktree_path": "/tmp/worktree",
                            "base_snapshot_id": "S0",
                            "execution_id": "exec-c",
                            "exit_code": 1,
                            "duration_ms": 1,
                            "stdout_tail": "",
                            "stderr_tail": "failed",
                            "stdout_truncated": False,
                            "stderr_truncated": False,
                            "timeout_seconds": 60,
                            "environment_policy": {
                                "cwd": "/tmp/worktree",
                                "env": "inherited",
                                "shell": False,
                            },
                        },
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "check_result record at index 0 is invalid" in output[0].payload["reason"]
    assert "payload [literal_error]" in output[0].payload["reason"]


def test_worker_smuggled_verification_record_rejected_atomically() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "state": "running",
                "task_region_id": "task-1",
                "candidate_id": "candidate-1",
            },
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
                "base_snapshot_id": "S0",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-v",
                "output_records": [
                    {
                        "record_id": "verification-forged",
                        "record_kind": "verification",
                        "producer_node_id": "worker-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [{"requirement_id": "R-1", "grade": "A"}],
                        },
                    }
                ],
            },
        ),
    )

    event_types = [event.event_type for event in output]
    assert event_types == ["callback_rejected_conflict"]
    assert "not produced by a verifier" in output[0].payload["reason"]
    assert "callback_accepted" not in event_types
    assert "output_record_accepted" not in event_types
    assert "verification_passed" not in event_types

    projected = _project([*events, *output])
    assert node_state(projected, "worker-1") == "running"
    assert leases_view(projected)["lease-1"].state == "active"
    assert project_task_states([*events, *output]).get("task-1") != "accepted"


def test_callback_rejects_output_record_producer_forgery_without_partial_events() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "planned"}, 1),
        _event(
            "node_created",
            {"node_id": "consumer-1", "kind": "verifier", "state": "blocked"},
            2,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-candidate",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "consumer-1",
                "to_port": "candidate_under_test",
                "required": True,
            },
            3,
        ),
        _event(
            "node_created",
            {"node_id": "verifier-evil", "kind": "verifier", "state": "running"},
            4,
        ),
        _event(
            "lease_granted",
            {"node_id": "verifier-evil", "lease_id": "lease-evil", "generation": 1},
            5,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-evil",
            lease_id="lease-evil",
            execution_id="exec-evil",
            idempotency_key="evil-key",
            payload_hash="hash-evil",
            payload={
                "payload_hash": "hash-evil",
                "output_records": [
                    {
                        "record_id": "forged-candidate",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "worker never ran"},
                    }
                ],
            },
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "producer_node_id does not match lease node" in output[0].payload["reason"]
    assert "output_record_accepted" not in [event.event_type for event in output]
    assert "input_bound" not in [event.event_type for event in output]

    projected = _project([*events, *output])
    assert input_bindings_for_node(projected, "consumer-1") == ()

    schedule_output = apply_command(
        projected,
        [*events, *output],
        "schedule_tick",
        {"max_grants": 10},
        _default_context([*events, *output], "schedule_tick"),
        FakeClock(),
        SequentialIdGenerator(),
    )

    assert not any(
        event.event_type in {"node_ready", "lease_granted"}
        and event.payload.get("node_id") == "consumer-1"
        for event in schedule_output
    )
    assert any(
        event.event_type == "node_deferred"
        and event.payload
        == {
            "node_id": "consumer-1",
            "reason": "missing_required_input:candidate_under_test",
        }
        for event in schedule_output
    )


def test_callback_with_mixed_honest_and_forged_records_rejected_atomically() -> None:
    events = [
        *_active_lease_events(),
        _event("node_created", {"node_id": "other-1", "kind": "worker", "state": "planned"}, 3),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-mixed",
                "output_records": [
                    {
                        "record_id": "honest-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "real"},
                    },
                    {
                        "record_id": "forged-1",
                        "record_kind": "output",
                        "producer_node_id": "other-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "forged"},
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "producer_node_id does not match lease node" in output[0].payload["reason"]


def test_callback_rejects_forged_file_state_record_atomically() -> None:
    events = [
        *_active_lease_events(),
        _event("node_created", {"node_id": "other-1", "kind": "worker", "state": "planned"}, 3),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-file-state",
                "output_records": [
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "other-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                    }
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "producer_node_id does not match lease node" in output[0].payload["reason"]
    assert "file_state_accepted" not in [event.event_type for event in output]


def test_callback_accepts_file_state_paths_within_lease_write_scope() -> None:
    output = _apply(
        _active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "repo", "paths": ["docs/**"]}]
        ),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-file-state-authorized",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "docs updated"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                        "tracked": [{"path": "docs/out.md", "status": "modified"}],
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]


def test_callback_allows_tool_cache_file_state_outside_write_scope() -> None:
    output = _apply(
        _active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "repo", "paths": ["docs/out.md"]}]
        ),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-file-state-tool-cache",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "docs updated"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                        "tracked": [{"path": "docs/out.md", "status": "modified"}],
                        "untracked": [
                            {
                                "path": ".claude/settings.local.json",
                                "classification": "tool_cache",
                            }
                        ],
                        "classifications": [
                            {"path": "docs/out.md", "classification": "source_code"},
                            {
                                "path": ".claude/settings.local.json",
                                "classification": "tool_cache",
                            },
                        ],
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]


def test_callback_rejects_file_state_path_outside_lease_write_scope() -> None:
    output = _apply(
        _active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "repo", "paths": ["docs/**"]}]
        ),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-file-state-outside-scope",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "src updated"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                        "tracked": [{"path": "src/app.py", "status": "modified"}],
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "file_state path outside lease write authority at index 1: src/app.py"
    )


def test_callback_rejects_file_state_path_with_only_read_authority() -> None:
    output = _apply(
        _active_lease_events_with_resource_claims(
            [{"mode": "read", "scope": "repo", "paths": ["docs/**"]}]
        ),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-file-state-read-only",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "docs updated"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                        "tracked": [{"path": "docs/out.md", "status": "modified"}],
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "file_state path outside lease write authority at index 1: docs/out.md"
    )


def test_callback_accepts_file_state_path_under_path_in_scope_write_claim() -> None:
    """Regression test for run 8feabee5.

    A planner-issued claim shaped like ``{"mode": "write", "scope": "src/orchestrator/graph"}``
    (path prefix stuffed into ``scope`` with no ``paths`` list) must still grant write
    authority over files beneath that path, via normalization in ``_claim_from_dict``.
    Before the fix this was rejected with "file_state path outside lease write authority".
    """
    output = _apply(
        _active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "src/orchestrator/graph"}]
        ),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-file-state-path-in-scope",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "graph module updated"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                        "tracked": [
                            {"path": "src/orchestrator/graph/commands.py", "status": "modified"}
                        ],
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == [
        "callback_accepted",
        "file_state_accepted",
        "output_record_accepted",
        "node_state_changed",
        "lease_released",
    ]


def test_callback_rejects_file_state_path_outside_path_in_scope_write_claim() -> None:
    """A path-in-scope write claim only authorizes paths beneath that prefix."""
    output = _apply(
        _active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "src/orchestrator/graph"}]
        ),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-file-state-path-in-scope-outside",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "unrelated module touched"},
                    },
                    {
                        "record_id": "file-state-1",
                        "record_kind": "file_state",
                        "producer_node_id": "worker-1",
                        "port": "file_state",
                        "schema": "FileStateRecord",
                        "snapshot_id": "snapshot-1",
                        "base_snapshot_id": "S0",
                        "verdict": "captured",
                        "tracked": [
                            {"path": "src/orchestrator/api/routers/graph.py", "status": "modified"}
                        ],
                    },
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "file_state path outside lease write authority at index 1: "
        "src/orchestrator/api/routers/graph.py"
    )


def test_callback_rejects_forged_file_state_rejected_node_id() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-file-state-rejected",
                "output_records": [],
                "file_state_rejected": {
                    "record_kind": "file_state_rejected",
                    "node_id": "other-1",
                    "reason": "file_state_rejected",
                    "classifications": [],
                    "rejected_paths": [],
                    "residue": [],
                },
            },
            complete_node=False,
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert "file_state_rejected node_id does not match lease node" in output[0].payload["reason"]
    assert "file_state_rejected" not in [event.event_type for event in output]


def test_callback_rejects_unregistered_output_port() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "node_created",
            {"node_id": "verifier-1", "kind": "verifier", "role": "verifier", "state": "blocked"},
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-candidate",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "required": True,
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "diagnostic-1",
                        "record_kind": "output",
                        "port": "diagnostic",
                        "schema": "DiagnosticRecord",
                        "value": {"summary": "not a candidate"},
                    }
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "output record at index 0 uses unknown output port: diagnostic"
    )


def test_callback_rejects_incompatible_explicit_record_type() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "record_type": "check_result",
                        "producer_node_id": "worker-1",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "done"},
                    }
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "output record at index 0 has incompatible record_type for candidate: check_result"
    )
    assert "output_record_accepted" not in [event.event_type for event in output]


def test_callback_rejects_explicit_producer_port_mismatch() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "producer_port": "check_result",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "done"},
                    }
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "output record at index 0 producer_port does not match port: check_result"
    )
    assert "output_record_accepted" not in [event.event_type for event in output]


def test_callback_rejects_explicit_record_run_id_mismatch() -> None:
    output = _apply(
        _active_lease_events(),
        "submit_callback",
        _callback_payload(
            payload={
                "payload_hash": "hash-a",
                "output_records": [
                    {
                        "record_id": "candidate-1",
                        "record_kind": "output",
                        "producer_node_id": "worker-1",
                        "run_id": "other-run",
                        "port": "candidate",
                        "schema": "ImplementationCandidate",
                        "value": {"summary": "done"},
                    }
                ],
            }
        ),
    )

    assert [event.event_type for event in output] == ["callback_rejected_conflict"]
    assert output[0].payload["reason"] == (
        "output record at index 0 run_id does not match callback run: other-run"
    )
    assert "output_record_accepted" not in [event.event_type for event in output]


def test_callback_rejected_stale() -> None:
    events = [
        *_active_lease_events(),
        _event("lease_revoked", {"node_id": "worker-1", "lease_id": "lease-1"}, 3),
    ]

    output = _apply(
        events, "submit_callback", _callback_payload(payload={"payload_hash": "hash-a"})
    )

    assert output[0].event_type == "callback_rejected_stale"


def test_callback_rejected_conflict() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "callback_accepted",
            {
                "node_id": "worker-1",
                "idempotency_key": "key-1",
                "payload": {"payload_hash": "hash-b"},
            },
            3,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(payload={"payload_hash": "hash-a"}),
    )

    assert output[0].event_type == "callback_rejected_conflict"


def test_callback_duplicate_returned() -> None:
    events = [
        *_active_lease_events(),
        _event(
            "callback_accepted",
            {
                "node_id": "worker-1",
                "idempotency_key": "key-1",
                "payload": {"payload_hash": "hash-a"},
            },
            3,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(payload={"payload_hash": "hash-a"}),
    )

    assert output[0].event_type == "callback_duplicate_returned"


def test_patch_accept_emits_graph_events() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-1",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {"node_id": "artifact-1", "kind": "artifact", "state": "planned"},
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["graph_patch_accepted", "node_created"]
    assert output[0].payload["patch_id"] == "patch-1"
    assert output[0].payload["proposed_by_node_id"] == "planner-1"
    assert output[0].payload["actor_role"] == "planner"
    assert output[0].payload["base_graph_position"] == -1


def test_patch_created_oversight_defaults_finite_execution_budget() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-oversight",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "oversight-1",
                        "kind": "oversight",
                        "role": "oversight",
                        "state": "planned",
                    },
                }
            ],
        },
    )

    created = next(event for event in output if event.event_type == "node_created")
    assert created.payload["attempt_number"] == 1
    assert created.payload["max_attempts"] == 3


def test_patch_create_edge_preserves_producer_class_constraints() -> None:
    output = _apply(
        [
            _event("run_lifecycle_changed", {"to_state": "active"}, 0),
            _event("node_created", {"node_id": "check-final", "kind": "check"}, 1),
        ],
        "submit_patch",
        {
            "patch_id": "patch-class-edge",
            "base_graph_position": 1,
            "ops": [
                {
                    "op": "create_edge",
                    "edge_id": "edge-verifier-class-final",
                    "from_node_id": "*",
                    "from_node_kind": "verifier",
                    "from_node_role": "verifier",
                    "from_port": "verification_report",
                    "to_node_id": "check-final",
                    "to_port": "verification_evidence",
                    "required": True,
                    "accepted_record_selector": {
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["graph_patch_accepted", "edge_created"]
    assert output[1].payload["from_node_kind"] == "verifier"
    assert output[1].payload["from_node_role"] == "verifier"


def test_submit_patch_rejects_verification_selector_with_status_before_acceptance() -> None:
    output = _apply(
        [
            _event("run_lifecycle_changed", {"to_state": "active"}, 0),
            _event(
                "node_created",
                {
                    "node_id": "verifier-1",
                    "kind": "verifier",
                    "role": "verifier",
                    "state": "completed",
                },
                1,
            ),
            _event(
                "node_created",
                {
                    "node_id": "planner-gap",
                    "kind": "planner",
                    "role": "gap_planner",
                    "state": "planned",
                },
                2,
            ),
        ],
        "submit_patch",
        {
            "patch_id": "patch-invalid-selector",
            "base_graph_position": 2,
            "ops": [
                {
                    "op": "create_edge",
                    "edge_id": "edge-invalid-selector",
                    "from_node_id": "verifier-1",
                    "from_port": "verification_report",
                    "to_node_id": "planner-gap",
                    "to_port": "verification_evidence",
                    "accepted_record_selector": {
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                        "status": "failed",
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload["command_type"] == "submit_patch"
    assert "payload [extra_forbidden]" in output[0].payload["reason"]


def test_submit_patch_rejects_legacy_verification_selector_value_status() -> None:
    output = _apply(
        [
            _event("run_lifecycle_changed", {"to_state": "active"}, 0),
            _event(
                "node_created",
                {
                    "node_id": "verifier-1",
                    "kind": "verifier",
                    "role": "verifier",
                    "state": "completed",
                },
                1,
            ),
            _event(
                "node_created",
                {
                    "node_id": "planner-gap",
                    "kind": "planner",
                    "role": "gap_planner",
                    "state": "planned",
                },
                2,
            ),
        ],
        "submit_patch",
        {
            "patch_id": "patch-invalid-legacy-selector",
            "base_graph_position": 2,
            "ops": [
                {
                    "op": "create_edge",
                    "edge_id": "edge-invalid-legacy-selector",
                    "from_node_id": "verifier-1",
                    "from_port": "verification_report",
                    "to_node_id": "planner-gap",
                    "to_port": "verification_evidence",
                    "accepted_record_selector": {
                        "record_kinds": ["verification_report"],
                        "value_matches": {"status": "failed"},
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert "payload [union_tag_not_found]" in output[0].payload["reason"]


def test_seed_compiled_events_rejects_invalid_edge_selector() -> None:
    output = _apply(
        [],
        "seed_compiled_events",
        {
            "events": [
                _event(
                    "edge_created",
                    {
                        "edge_id": "edge-invalid-selector",
                        "from_node_id": "verifier-1",
                        "from_port": "verification_report",
                        "to_node_id": "planner-gap",
                        "to_port": "verification_evidence",
                        "accepted_record_selector": {
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                            "status": "failed",
                        },
                    },
                    1,
                    canonicalize=False,
                )
            ],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload["command_type"] == "seed_compiled_events"
    assert "payload [extra_forbidden]" in output[0].payload["reason"]


def test_seed_compiled_events_rejects_invalid_verification_report_record() -> None:
    output = _apply(
        [],
        "seed_compiled_events",
        {
            "events": [
                _event(
                    "output_record_accepted",
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "failed",
                        "value": {
                            "outcome": "failed",
                            "grades": [{"requirement_id": "R-1", "grade": "F"}],
                        },
                    },
                    1,
                    canonicalize=False,
                )
            ],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload["command_type"] == "seed_compiled_events"
    assert output[0].payload["reason"] == "malformed event [malformed_seed_event]"


def test_seed_compiled_events_rejects_legacy_selector_key() -> None:
    output = _apply(
        [],
        "seed_compiled_events",
        {
            "events": [
                _event(
                    "edge_created",
                    {
                        "edge_id": "edge-invalid-selector",
                        "from_node_id": "verifier-1",
                        "from_port": "verification_report",
                        "to_node_id": "planner-gap",
                        "to_port": "verification_evidence",
                        "accepted_record_selector": {
                            "record_kinds": ["verification_report"],
                        },
                    },
                    1,
                )
            ],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload["command_type"] == "seed_compiled_events"
    assert "payload [union_tag_not_found]" in output[0].payload["reason"]


def test_patch_rejects_planner_authored_verifier_candidate_id() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-verifier-candidate",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "verifier-1",
                        "kind": "verifier",
                        "role": "verifier",
                        "state": "planned",
                        "candidate_id": "candidate-llm-authored",
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["graph_patch_rejected"], output[0].payload
    assert (
        output[0].payload["reason"]
        == "node verifier-1 must not declare candidate_id; verifiers derive the "
        "candidate from the required candidate_under_test input edge"
    )


def test_patch_rejects_planner_authored_check_candidate_id() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-check-candidate",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "check-1",
                        "kind": "check",
                        "role": "invariant_gate",
                        "state": "planned",
                        "candidate_id": "candidate-llm-authored",
                        "command_definition": {"id": "unit-check", "argv": ["true"]},
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["graph_patch_rejected"], output[0].payload
    assert (
        output[0].payload["reason"]
        == "node check-1 must not declare candidate_id; checks derive evaluated "
        "candidates from bound candidate or verification evidence inputs"
    )


def test_patch_rejection_redacts_malformed_op_input() -> None:
    secret = "sk-patch-op-secret"
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-secret",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_edge",
                    "accepted_record_selector": {"record_type": secret},
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    reason = output[0].payload["reason"]
    assert secret not in reason
    assert "malformed_patch" in reason
    assert "payload [union_tag_invalid]" in reason
    assert "union_tag_invalid" in reason
    assert len(reason) <= 1_000


def test_patch_rejection_redacts_unknown_operation_key_and_value() -> None:
    secret_key = "sk_patch_operation_secret_key"
    secret_value = "sk-patch-operation-value"
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-secret-key",
            "base_graph_position": -1,
            "ops": [{"op": "create_node", secret_key: secret_value}],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    reason = output[0].payload["reason"]
    assert secret_key not in reason
    assert secret_value not in reason
    assert "malformed_patch" in reason
    assert "payload [extra_forbidden]" in reason


def test_patch_rejected_after_run_cancellation() -> None:
    events = [
        _event(
            "run_lifecycle_changed",
            {"from_state": "active", "to_state": "cancelled", "trigger": "cancel_command_accepted"},
            1,
        )
    ]

    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "patch-after-cancel",
            "base_graph_position": 1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {"node_id": "artifact-1", "kind": "artifact", "state": "planned"},
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload == {
        "command_type": "submit_patch",
        "reason": "run_not_active:cancelled",
    }


def test_human_operator_can_repair_paused_graph_before_resume() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "paused"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-failed",
                "kind": "worker",
                "role": "builder",
                "state": "failed",
                "task_region_id": "region-1",
                "objective": "Retry the failed work.",
                "acceptance": ["Replacement completes the failed work"],
                "access_mode": "write",
                "effect_contract": "effectful_write",
            },
            1,
        ),
    ]

    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "operator-repair",
            "base_graph_position": 1,
            "ops": [
                {"op": "retire_node", "node_id": "worker-failed"},
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "worker-replacement",
                        "kind": "worker",
                        "role": "builder",
                        "state": "planned",
                        "task_region_id": "region-1",
                        "objective": "Retry the failed work.",
                        "acceptance": ["Replacement completes the failed work"],
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                    },
                },
            ],
        },
        context=PatchCommandContext(
            run_id="run-1",
            current_graph_position=1,
            actor=Actor(kind=ActorKind.HUMAN, id="human-operator", role="operator"),
            actor_role="human",
            proposed_by_node_id="human-operator",
        ),
    )

    assert any(event.event_type == "graph_patch_accepted" for event in output)
    assert any(
        event.event_type == "node_state_changed"
        and event.payload["node_id"] == "worker-failed"
        and event.payload["new_state"] == "retired"
        for event in output
    )


def test_paused_human_patch_must_be_current_equivalent_failed_node_repair() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "paused"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-failed",
                "kind": "worker",
                "role": "builder",
                "state": "failed",
                "task_region_id": "region-1",
                "semantic_stage": "discovery",
                "access_mode": "read_only",
            },
            1,
        ),
    ]
    context = PatchCommandContext(
        run_id="run-1",
        current_graph_position=1,
        actor=Actor(kind=ActorKind.HUMAN, id="human-operator", role="operator"),
        actor_role="human",
        proposed_by_node_id="human-operator",
    )

    stale = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "stale-repair",
            "base_graph_position": 0,
            "ops": [
                {"op": "retire_node", "node_id": "worker-failed"},
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "replacement",
                        "kind": "worker",
                        "role": "builder",
                        "task_region_id": "region-1",
                        "semantic_stage": "discovery",
                        "objective": "Retry discovery.",
                        "acceptance": ["Produce the discovery artifact"],
                        "access_mode": "read_only",
                    },
                },
            ],
        },
        context=context,
    )
    unsafe = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "unsafe-repair",
            "base_graph_position": 1,
            "ops": [{"op": "retire_node", "node_id": "worker-failed"}],
        },
        context=context,
    )

    assert stale[0].event_type == "graph_patch_rejected"
    assert stale[0].payload["reason"] == "paused human repair requires the current graph position"
    assert unsafe[0].event_type == "graph_patch_rejected"
    assert unsafe[0].payload["reason"] == (
        "paused human repair requires exactly one executable replacement node"
    )


@pytest.mark.parametrize(
    ("mutation", "reason_fragment"),
    [
        ("drop_bound_requirements", "preserve bound_requirement_ids"),
        ("drop_input_contract", "preserve inputs"),
        ("drop_requirement_edge", "preserve required incoming edge"),
        ("drop_semantic_edge", "preserve required outgoing edge"),
        ("alter_selector", "preserve required outgoing edge"),
        ("alter_hydration", "preserve required outgoing edge"),
        ("alter_consumer", "preserve required outgoing edge"),
    ],
)
def test_paused_human_repair_preserves_failed_node_semantic_topology(
    mutation: str,
    reason_fragment: str,
) -> None:
    requirement_input = {
        "port": "requirement_1",
        "direction": "input",
        "schema": "Requirement",
        "required": True,
    }
    semantic_output = {
        "port": "semantic_artifact",
        "direction": "output",
        "schema": "SemanticArtifact",
        "record_layers": ["graph_record"],
        "required": True,
    }
    semantic_selector = {
        "record_type": "semantic_artifact",
        "schema": "SemanticArtifact",
        "semantic_schema_id": "implementation-plan",
        "semantic_schema_version": 1,
        "authority_status": "accepted",
    }
    events = [
        _event("run_lifecycle_changed", {"to_state": "paused"}, 0),
        _event(
            "node_created",
            {"node_id": "requirement-a", "kind": "requirement", "state": "completed"},
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-failed",
                "kind": "worker",
                "role": "discovery",
                "state": "failed",
                "task_region_id": "discovery-region",
                "semantic_stage": "discovery",
                "semantic_schema_id": "implementation-plan",
                "semantic_schema_version": 1,
                "access_mode": "read_only",
                "base_snapshot_selection": "run_baseline",
                "bound_requirement_ids": ["requirement-a"],
                "inputs": [requirement_input],
                "outputs": [semantic_output],
                "objective": "Retry discovery.",
                "acceptance": ["Produce the same typed plan"],
            },
            2,
        ),
        _event(
            "node_created",
            {"node_id": "verifier-a", "kind": "verifier", "state": "planned"},
            3,
        ),
        _event(
            "node_created",
            {"node_id": "verifier-other", "kind": "verifier", "state": "planned"},
            4,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "requirement-to-old",
                "from_node_id": "requirement-a",
                "from_port": "requirement",
                "to_node_id": "worker-failed",
                "to_port": "requirement_1",
                "required": True,
                "accepted_record_selector": {"record_type": "requirement_record"},
                "prompt_hydration_policy": "structured_json",
            },
            5,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "old-to-verifier",
                "from_node_id": "worker-failed",
                "from_port": "semantic_artifact",
                "to_node_id": "verifier-a",
                "to_port": "semantic_artifact",
                "required": True,
                "accepted_record_selector": semantic_selector,
                "prompt_hydration_policy": "structured_json",
            },
            6,
        ),
    ]
    replacement: dict[str, Any] = {
        "node_id": "worker-replacement",
        "kind": "worker",
        "role": "discovery",
        "state": "planned",
        "task_region_id": "discovery-region",
        "semantic_stage": "discovery",
        "semantic_schema_id": "implementation-plan",
        "semantic_schema_version": 1,
        "access_mode": "read_only",
        "base_snapshot_selection": "run_baseline",
        "bound_requirement_ids": ["requirement-a"],
        "inputs": [requirement_input],
        "outputs": [semantic_output],
        "objective": "Retry discovery.",
        "acceptance": ["Produce the same typed plan"],
    }
    requirement_edge: dict[str, Any] | None = {
        "op": "create_edge",
        "edge_id": "requirement-to-replacement",
        "from_node_id": "requirement-a",
        "from_port": "requirement",
        "to_node_id": "worker-replacement",
        "to_port": "requirement_1",
        "required": True,
        "accepted_record_selector": {"record_type": "requirement_record"},
        "prompt_hydration_policy": "structured_json",
    }
    semantic_edge: dict[str, Any] | None = {
        "op": "create_edge",
        "edge_id": "replacement-to-verifier",
        "from_node_id": "worker-replacement",
        "from_port": "semantic_artifact",
        "to_node_id": "verifier-a",
        "to_port": "semantic_artifact",
        "required": True,
        "accepted_record_selector": semantic_selector,
        "prompt_hydration_policy": "structured_json",
    }
    if mutation == "drop_bound_requirements":
        replacement["bound_requirement_ids"] = []
    elif mutation == "drop_input_contract":
        replacement["inputs"] = []
    elif mutation == "drop_requirement_edge":
        requirement_edge = None
    elif mutation == "drop_semantic_edge":
        semantic_edge = None
    elif mutation == "alter_selector":
        assert semantic_edge is not None
        semantic_edge["accepted_record_selector"] = {
            **semantic_selector,
            "semantic_schema_version": 2,
        }
    elif mutation == "alter_hydration":
        assert semantic_edge is not None
        semantic_edge["prompt_hydration_policy"] = "inline_summary"
    else:
        assert semantic_edge is not None
        semantic_edge["to_node_id"] = "verifier-other"
    ops = [
        {"op": "retire_node", "node_id": "worker-failed"},
        {"op": "create_node", "node": replacement},
        *[edge for edge in (requirement_edge, semantic_edge) if edge is not None],
    ]

    output = _apply(
        events,
        "submit_patch",
        {"patch_id": f"repair-{mutation}", "base_graph_position": 6, "ops": ops},
        context=PatchCommandContext(
            run_id="run-1",
            current_graph_position=6,
            actor=Actor(kind=ActorKind.HUMAN, id="human-operator", role="operator"),
            actor_role="human",
            proposed_by_node_id="human-operator",
        ),
    )

    assert output[0].event_type == "graph_patch_rejected"
    assert reason_fragment in output[0].payload["reason"]


def _live_shaped_blocked_legacy_repair() -> tuple[list[EventEnvelope], dict[str, Any]]:
    old_id = "worker-reliable-plan-recovery"
    replacement_id = "worker-reliable-plan-recovery-v2"
    reason = "submission quality gate contract is invalid: worker effect_contract is missing"
    authority = {
        "allowed_actions": ["submit_records", "request_clarification", "raise_appeal"],
        "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["."]}],
    }
    old_node = {
        "node_id": old_id,
        "kind": "worker",
        "role": "fixer",
        "state": "blocked",
        "task_region_id": "reliable-plan-recovery-attempt",
        "attempt_number": 2,
        "candidate_id": "semantic-artifact-recovery-4b5fcd8b",
        "failed_candidate_id": (
            "semantic-artifact-exec-2b7cc9e419e141679ef1c6188a7f3a87-semantic_artifact"
        ),
        "base_snapshot_selection": "run_baseline",
        "access_mode": "write",
        "semantic_stage": "corrective_work",
        "semantic_schema_id": "reliable-plan-implementation-plan",
        "semantic_schema_version": 1,
        "bound_requirement_ids": ["dynamic_feature_acceptance"],
        "objective": "Repair the failed reliable-plan implementation candidate.",
        "scope": "Preserve the accepted plan and correct the failed implementation.",
        "acceptance": ["Replacement produces a verifiable candidate and semantic artifact"],
        "invariants": ["Preserve accepted reliable-plan semantics"],
        "prohibited_actions": ["Do not widen the accepted plan"],
        "authority": authority,
    }
    events = [
        _event("run_lifecycle_changed", {"to_state": "paused"}, 0),
        _event(
            "node_created",
            {
                "node_id": "verifier-discovery",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
            },
            1,
        ),
        _event("node_created", old_node, 2),
        _event(
            "node_created",
            {
                "node_id": "verifier-recovery",
                "kind": "verifier",
                "role": "verifier",
                "state": "planned",
            },
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "failed-report-to-old",
                "from_node_id": "verifier-discovery",
                "from_port": "verification_report",
                "to_node_id": old_id,
                "to_port": "verification_report",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "record_id": "failed-verification-live",
                },
                "prompt_hydration_policy": "structured_json",
            },
            4,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "old-candidate-to-verifier",
                "from_node_id": old_id,
                "from_port": "candidate",
                "to_node_id": "verifier-recovery",
                "to_port": "candidate_under_test",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                },
                "prompt_hydration_policy": "structured_json",
            },
            5,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "old-semantic-to-verifier",
                "from_node_id": old_id,
                "from_port": "semantic_artifact",
                "to_node_id": "verifier-recovery",
                "to_port": "semantic_artifact",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "semantic_artifact",
                    "schema": "SemanticArtifact",
                    "semantic_schema_id": "reliable-plan-implementation-plan",
                    "semantic_schema_version": 1,
                },
                "prompt_hydration_policy": "structured_json",
            },
            6,
        ),
        _event(
            "lease_granted",
            {"lease_id": "lease-old", "node_id": old_id, "generation": 1},
            7,
        ),
        _event(
            "lease_revoked",
            {"lease_id": "lease-old", "node_id": old_id, "generation": 1, "reason": reason},
            8,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": f"failure-{old_id}-lease-old",
                "record_kind": "graph_record",
                "record_type": "failure_record",
                "producer_node_id": old_id,
                "port": "failure_record",
                "schema": "FailureRecord",
                "value": {
                    "failed_node_id": old_id,
                    "phase": "runtime",
                    "failure_class": "infrastructure_failure",
                    "error_class": "runtime_death_recovery_required",
                    "retryable": True,
                    "lease_id": "lease-old",
                    "reason": reason,
                },
            },
            9,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": f"recovery-plan-{old_id}-lease-old",
                "record_kind": "output",
                "record_type": "recovery_plan",
                "producer_node_id": old_id,
                "port": "recovery_plan",
                "schema": "RecoveryPlan",
                "value": {
                    "action": "pause",
                    "responsible_actor": "controller",
                    "graph_changes": [
                        {"op": "set_node_state", "node_id": old_id, "state": "blocked"}
                    ],
                    "reason": reason,
                    "failure_class": "infrastructure_failure",
                    "retry_basis": "no_differentiating_action",
                },
            },
            10,
        ),
        _event(
            "node_deferred",
            {
                "node_id": old_id,
                "reason": f"recovery_authorization_required:failure-{old_id}-lease-old",
            },
            11,
        ),
    ]
    replacement = {**old_node, "node_id": replacement_id, "state": "planned"}
    replacement["effect_contract"] = "effectful_write"
    patch = {
        "patch_id": "repair-live-blocked-worker",
        "base_graph_position": 11,
        "ops": [
            {"op": "retire_node", "node_id": old_id},
            {"op": "create_node", "node": replacement},
            {
                "op": "create_edge",
                "edge_id": "failed-report-to-replacement",
                "from_node_id": "verifier-discovery",
                "from_port": "verification_report",
                "to_node_id": replacement_id,
                "to_port": "verification_report",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "record_id": "failed-verification-live",
                },
                "prompt_hydration_policy": "structured_json",
            },
            {
                "op": "create_edge",
                "edge_id": "replacement-candidate-to-verifier",
                "from_node_id": replacement_id,
                "from_port": "candidate",
                "to_node_id": "verifier-recovery",
                "to_port": "candidate_under_test",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                },
                "prompt_hydration_policy": "structured_json",
            },
            {
                "op": "create_edge",
                "edge_id": "replacement-semantic-to-verifier",
                "from_node_id": replacement_id,
                "from_port": "semantic_artifact",
                "to_node_id": "verifier-recovery",
                "to_port": "semantic_artifact",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "semantic_artifact",
                    "schema": "SemanticArtifact",
                    "semantic_schema_id": "reliable-plan-implementation-plan",
                    "semantic_schema_version": 1,
                },
                "prompt_hydration_policy": "structured_json",
            },
        ],
    }
    return events, patch


def test_paused_human_can_repair_exact_live_shaped_blocked_legacy_worker() -> None:
    events, patch = _live_shaped_blocked_legacy_repair()

    output = _apply(
        events,
        "submit_patch",
        patch,
        context=PatchCommandContext(
            run_id="run-1",
            current_graph_position=11,
            actor=Actor(kind=ActorKind.HUMAN, id="human-operator", role="operator"),
            actor_role="human",
            proposed_by_node_id="human-operator",
        ),
    )

    assert output[0].event_type == "graph_patch_accepted", output[0].payload.get("reason")
    created = next(event for event in output if event.event_type == "node_created")
    assert created.payload["node_id"] == "worker-reliable-plan-recovery-v2"
    assert created.payload["effect_contract"] == "effectful_write"
    assert len([event for event in output if event.event_type == "edge_created"]) == 3


@pytest.mark.parametrize(
    "mutation",
    [
        "stale",
        "leased",
        "missing_blocker",
        "changed_semantics",
        "extra_edge",
        "still_invalid",
        "completed_state",
        "forged_timeout",
        "forged_baseline_failure",
        "changed_recovery_lineage",
        "changed_priority",
        "unknown_field",
    ],
)
def test_paused_human_live_shaped_legacy_repair_fails_closed(mutation: str) -> None:
    events, patch = _live_shaped_blocked_legacy_repair()
    if mutation == "stale":
        patch["base_graph_position"] = 10
    elif mutation == "leased":
        events.append(
            _event(
                "lease_granted",
                {
                    "lease_id": "lease-active",
                    "node_id": "worker-reliable-plan-recovery",
                    "generation": 2,
                },
                12,
            )
        )
        patch["base_graph_position"] = 12
    elif mutation == "missing_blocker":
        events = events[:9]
        patch["base_graph_position"] = 8
    elif mutation == "changed_semantics":
        patch["ops"][1]["node"]["scope"] = "Widen the accepted plan."
    elif mutation == "extra_edge":
        patch["ops"].append(
            {
                "op": "create_edge",
                "edge_id": "extra-topology",
                "from_node_id": "worker-reliable-plan-recovery-v2",
                "from_port": "candidate",
                "to_node_id": "verifier-discovery",
                "to_port": "candidate_under_test",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                },
            }
        )
    elif mutation == "still_invalid":
        del patch["ops"][1]["node"]["effect_contract"]
    elif mutation == "completed_state":
        patch["ops"][1]["node"]["state"] = "completed"
    elif mutation == "forged_timeout":
        patch["ops"][1]["node"]["acceptance_command_timeout_seconds"] = 3600
    elif mutation == "forged_baseline_failure":
        patch["ops"][1]["node"]["accepted_baseline_failure_fingerprints"] = [
            "forged-baseline-failure"
        ]
    elif mutation == "changed_recovery_lineage":
        patch["ops"][1]["node"]["recovery_of_node_id"] = "different-node"
    elif mutation == "changed_priority":
        patch["ops"][1]["node"]["priority"] = "critical"
    else:
        patch["ops"][1]["node"]["future_unreviewed_contract"] = "unsafe"
    position = max(event.position for event in events)

    output = _apply(
        events,
        "submit_patch",
        patch,
        context=PatchCommandContext(
            run_id="run-1",
            current_graph_position=position,
            actor=Actor(kind=ActorKind.HUMAN, id="human-operator", role="operator"),
            actor_role="human",
            proposed_by_node_id="human-operator",
        ),
    )

    assert [event.event_type for event in output] == ["graph_patch_rejected"]
    assert output[0].payload["patch_id"] == "repair-live-blocked-worker"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("role", "builder"),
        ("task_region_id", "different-region"),
        ("attempt_number", 3),
        ("candidate_id", "different-candidate"),
        ("failed_candidate_id", "different-failed-candidate"),
        ("semantic_stage", "effectful_batch"),
        ("semantic_schema_id", "different-schema"),
        ("semantic_schema_version", 2),
        ("bound_requirement_ids", ["different-requirement"]),
        ("objective", "Different objective."),
        ("scope", "Different scope."),
        ("acceptance", ["Different acceptance"]),
        ("invariants", ["Different invariant"]),
        ("prohibited_actions", ["Different prohibition"]),
        (
            "authority",
            {
                "allowed_actions": ["submit_records"],
                "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["."]}],
            },
        ),
    ],
)
def test_paused_human_live_repair_rejects_every_persisted_contract_mutation(
    field: str,
    value: Any,
) -> None:
    events, patch = _live_shaped_blocked_legacy_repair()
    patch["ops"][1]["node"][field] = value

    output = _apply(
        events,
        "submit_patch",
        patch,
        context=PatchCommandContext(
            run_id="run-1",
            current_graph_position=11,
            actor=Actor(kind=ActorKind.HUMAN, id="human-operator", role="operator"),
            actor_role="human",
            proposed_by_node_id="human-operator",
        ),
    )

    assert [event.event_type for event in output] == ["graph_patch_rejected"]


def test_non_human_patch_remains_rejected_while_graph_is_paused() -> None:
    events = [_event("run_lifecycle_changed", {"to_state": "paused"}, 0)]

    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "planner-while-paused",
            "base_graph_position": 0,
            "ops": [],
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload["reason"] == "run_not_active:paused"


def test_patch_accept_adds_default_worker_write_authority() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-worker",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "worker-1",
                        "kind": "worker",
                        "role": "builder",
                        "state": "planned",
                        "task_region_id": "region-1",
                        "candidate_id": "candidate-1",
                        "attempt_number": 1,
                        "objective": "Implement a candidate that satisfies the bound requirements.",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "acceptance": ["candidate satisfies the bound requirements"],
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["graph_patch_accepted", "node_created"]
    assert output[1].payload["authority"]["resource_claims"] == [
        {"mode": "write", "scope": "repo", "paths": ["."]}
    ]


def _discovery_read_only_worker_node(**overrides: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "node_id": "worker-1",
        "kind": "worker",
        "role": "discovery",
        "state": "planned",
        "task_region_id": "region-1",
        "candidate_id": "candidate-1",
        "attempt_number": 1,
        "objective": "Investigate root cause and report findings.",
        "access_mode": "read_only",
        "effect_contract": "read_only_semantic",
        "acceptance": ["root cause identified and documented"],
    }
    node.update(overrides)
    return node


def test_patch_accept_grants_read_authority_to_read_only_worker() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-worker-read-only",
            "base_graph_position": -1,
            "ops": [{"op": "create_node", "node": _discovery_read_only_worker_node()}],
        },
    )

    assert [event.event_type for event in output] == ["graph_patch_accepted", "node_created"]
    assert output[1].payload["authority"]["resource_claims"] == [
        {"mode": "read", "scope": "repo", "paths": ["."]}
    ]


def test_patch_accept_grants_read_authority_when_read_only_worker_declares_empty_claims() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-worker-read-only-empty-claims",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": _discovery_read_only_worker_node(authority={"resource_claims": []}),
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["graph_patch_accepted", "node_created"]
    assert output[1].payload["authority"]["resource_claims"] == [
        {"mode": "read", "scope": "repo", "paths": ["."]}
    ]


def test_read_only_worker_cannot_be_escalated_to_write_authority() -> None:
    first_output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-worker-read-only-escalation",
            "base_graph_position": -1,
            "ops": [{"op": "create_node", "node": _discovery_read_only_worker_node()}],
        },
    )

    current_position = max(event.position for event in first_output)
    second_output = _apply(
        [*first_output],
        "submit_patch",
        {
            "patch_id": "patch-worker-escalate",
            "base_graph_position": current_position,
            "ops": [
                {
                    "op": "set_resource_claims",
                    "node_id": "worker-1",
                    "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["."]}],
                }
            ],
        },
    )

    assert [event.event_type for event in second_output] == ["graph_patch_rejected"]
    assert second_output[0].payload["reason"] == "resource claim escalation for worker-1: write"


def test_read_only_worker_with_external_claim_cannot_be_escalated_to_write() -> None:
    external_claim = {
        "mode": "external",
        "scope": "web-search",
        "external_resource_key": "web-search",
    }
    first_output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-worker-read-only-external-claim",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": _discovery_read_only_worker_node(
                        authority={"resource_claims": [external_claim]}
                    ),
                }
            ],
        },
    )

    assert [event.event_type for event in first_output] == ["graph_patch_accepted", "node_created"]
    materialized_claims = first_output[1].payload["authority"]["resource_claims"]
    assert external_claim in materialized_claims
    assert {"mode": "read", "scope": "repo", "paths": ["."]} in materialized_claims

    current_position = max(event.position for event in first_output)
    second_output = _apply(
        [*first_output],
        "submit_patch",
        {
            "patch_id": "patch-worker-external-claim-escalate",
            "base_graph_position": current_position,
            "ops": [
                {
                    "op": "set_resource_claims",
                    "node_id": "worker-1",
                    "resource_claims": [{"mode": "write", "scope": "repo", "paths": ["."]}],
                }
            ],
        },
    )

    assert [event.event_type for event in second_output] == ["graph_patch_rejected"]
    assert second_output[0].payload["reason"] == "resource claim escalation for worker-1: write"


def test_patch_accept_emits_human_gate_request_record_and_binding() -> None:
    events = [
        _event(
            "node_created",
            {"node_id": "planner-1", "kind": "planner", "role": "planner", "state": "running"},
            1,
        )
    ]
    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "patch-human-gate",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "gate-review",
                        "kind": "human_gate",
                        "state": "planned",
                        "reason": "Review graph expansion.",
                        "decision_request": {
                            "decision_type": "approval",
                            "options": ["approve", "reject"],
                            "default_option": "reject",
                            "consequence_summary": "Review graph expansion.",
                        },
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == [
        "graph_patch_accepted",
        "node_created",
        "output_record_accepted",
        "edge_created",
        "input_bound",
    ]
    request_record = output[2].payload
    assert request_record == {
        "record_id": "decision-request-gate-review",
        "record_kind": "graph_record",
        "record_type": "decision_request",
        "producer_node_id": "gate-review",
        "port": "decision_request",
        "schema": "DecisionRequest",
        "value": {
            "decision_type": "approval",
            "options": ["approve", "reject"],
            "default_option": "reject",
            "consequence_summary": "Review graph expansion.",
        },
    }
    assert output[3].payload == {
        "edge_id": "edge-decision-request-gate-review-to-gate-review-decision_request",
        "from_node_id": "gate-review",
        "from_port": "decision_request",
        "to_node_id": "gate-review",
        "to_port": "decision_request",
        "required": True,
        "dependency_type": "input_binding",
        "accepted_record_selector": {
            "record_type": "decision_request",
            "schema": "DecisionRequest",
        },
        "binding_policy": "bind_first",
    }
    assert output[4].payload == {
        "edge_id": "edge-decision-request-gate-review-to-gate-review-decision_request",
        "to_node_id": "gate-review",
        "to_port": "decision_request",
        "record_ids": ["decision-request-gate-review"],
        "bound_at_position": 0,
        "binding_policy": "bind_first",
    }
    projected = _project([*events, *output])
    projection_from_checkpoint(projection_to_checkpoint(projected))
    binding = input_binding_for_port(projected, "gate-review", "decision_request")
    assert binding is not None
    assert binding.record_ids == ["decision-request-gate-review"]


def test_patch_accept_emits_authority_request_record_and_binding() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-authority-request",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "gate-authority",
                        "kind": "authority_request",
                        "state": "planned",
                        "authority_request_record": {
                            "requested_authority": ["repo:docs/**:write"],
                            "target_node_id": "worker-docs",
                            "reason": "Worker needs docs write access.",
                        },
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == [
        "graph_patch_accepted",
        "node_created",
        "output_record_accepted",
        "edge_created",
        "input_bound",
    ]
    assert output[2].payload == {
        "record_id": "authority-request-gate-authority",
        "record_kind": "graph_record",
        "record_type": "authority_request_record",
        "producer_node_id": "gate-authority",
        "port": "authority_request_record",
        "schema": "AuthorityRequest",
        "value": {
            "requested_authority": ["repo:docs/**:write"],
            "target_node_id": "worker-docs",
            "reason": "Worker needs docs write access.",
        },
    }
    assert output[3].payload["to_port"] == "authority_request_record"
    assert output[4].payload["record_ids"] == ["authority-request-gate-authority"]


def test_patch_accepts_authority_request_typed_record_envelope() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-authority-request-envelope",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "gate-authority",
                        "kind": "authority_request",
                        "state": "planned",
                        "authority_request_record": {
                            "record_type": "authority_request_record",
                            "schema": "AuthorityRequest",
                            "value": {
                                "requested_authority": ["repo:docs/**:write"],
                                "target_node_id": "worker-docs",
                                "reason": "Worker needs docs write access.",
                            },
                        },
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == [
        "graph_patch_accepted",
        "node_created",
        "output_record_accepted",
        "edge_created",
        "input_bound",
    ]
    assert output[2].payload["value"] == {
        "requested_authority": ["repo:docs/**:write"],
        "target_node_id": "worker-docs",
        "reason": "Worker needs docs write access.",
    }


def test_patch_accepts_authority_request_edge_to_worker_authority_input() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-authority-gated-worker",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "authority-docs-write",
                        "kind": "authority_request",
                        "state": "planned",
                        "authority_request_record": {
                            "requested_authority": ["repo:docs/**:write"],
                            "target_node_id": "worker-docs-authorized",
                            "reason": "Worker needs docs write access.",
                        },
                    },
                },
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "worker-docs-authorized",
                        "kind": "worker",
                        "role": "builder",
                        "state": "planned",
                        "task_region_id": "authority-product-proof",
                        "candidate_id": "candidate-docs-authorized",
                        "objective": "Implement a candidate that satisfies the bound requirements.",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "acceptance": ["candidate satisfies the bound requirements"],
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": "edge-authority-docs-write-to-worker-docs-authorized",
                    "from_node_id": "authority-docs-write",
                    "from_port": "authority_decision",
                    "to_node_id": "worker-docs-authorized",
                    "to_port": "authority",
                    "required": True,
                    "accepted_record_selector": {
                        "record_type": "authority_decision",
                        "schema": "AuthorityDecision",
                    },
                },
            ],
        },
    )

    assert [event.event_type for event in output] == [
        "graph_patch_accepted",
        "node_created",
        "output_record_accepted",
        "edge_created",
        "input_bound",
        "node_created",
        "edge_created",
    ]
    assert output[-1].payload["to_port"] == "authority"


def test_patch_rejects_malformed_request_gate_record() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-bad-request",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "gate-review",
                        "kind": "human_gate",
                        "state": "planned",
                        "decision_request": {
                            "decision_type": "approval",
                            "options": ["approve"],
                            "default_option": "reject",
                            "consequence_summary": "Review graph expansion.",
                        },
                    },
                }
            ],
        },
    )

    assert [event.event_type for event in output] == ["graph_patch_rejected"]
    assert output[0].payload["patch_id"] == "patch-bad-request"
    assert "invalid_request_record" in output[0].payload["reason"]
    assert "payload [value_error]" in output[0].payload["reason"]


def test_gap_planner_no_op_patch_accepts_through_submit_patch() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "gap-no-op",
            "base_graph_position": -1,
            "ops": [],
        },
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=-1,
            proposed_by_node_id="gap-planner-1",
            actor_role="gap_planner",
        ),
    )

    assert [event.event_type for event in output] == ["graph_patch_accepted"]
    assert output[0].payload["actor_role"] == "gap_planner"


def test_gap_planner_corrective_work_patch_accepts_through_submit_patch() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "gap-corrective",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "corrective-worker-1",
                        "kind": "worker",
                        "role": "builder",
                        "state": "planned",
                        "task_region_id": "corrective_work_region",
                        "objective": "Produce a corrective candidate that resolves the classified gap.",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "acceptance": ["corrective candidate resolves the classified gap"],
                    },
                }
            ],
        },
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=-1,
            proposed_by_node_id="gap-planner-1",
            actor_role="gap_planner",
        ),
    )

    assert [event.event_type for event in output] == ["graph_patch_accepted", "node_created"]
    assert output[1].payload["task_region_id"] == "corrective_work_region"


def test_patch_accept_emits_events_for_all_v1_ops() -> None:
    events = [
        _event(
            "node_created",
            {
                "node_id": "worker-claim",
                "kind": "worker",
                "state": "planned",
                "resource_claims": [{"mode": "graph_write", "scope": "repo"}],
            },
            0,
        ),
        _event(
            "node_created", {"node_id": "worker-actions", "kind": "worker", "state": "planned"}, 1
        ),
    ]
    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "patch-v1",
            "base_graph_position": 1,
            "ops": [
                {
                    "op": "create_gate",
                    "node_id": "gate-1",
                    "task_region_id": "task-1",
                    "predecessor_node_ids": ["worker-claim"],
                },
                {
                    "op": "create_revision_attempt",
                    "task_region_id": "task-1",
                    "failed_candidate_id": "cand-1",
                    "worker_node": {
                        "node_id": "worker-revision-2",
                        "kind": "worker",
                        "role": "builder",
                        "state": "planned",
                        "objective": "Produce a corrected candidate.",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "acceptance": ["candidate resolves the failed requirement"],
                    },
                    "verifier_node": {
                        "node_id": "verifier-revision-2",
                        "kind": "verifier",
                        "role": "verifier",
                        "state": "planned",
                    },
                },
                {
                    "op": "create_appeal",
                    "node_id": "appeal-1",
                    "appealed_node_id": "verify-1",
                    "appeal_type": "invalid_test",
                },
                {
                    "op": "set_resource_claims",
                    "node_id": "worker-claim",
                    "resource_claims": [{"mode": "read", "scope": "repo"}],
                },
                {
                    "op": "set_allowed_actions",
                    "node_id": "worker-actions",
                    "allowed_actions": ["submit_records"],
                },
                {
                    "op": "mark_plan_region_suspect",
                    "region_node_ids": ["region-1"],
                    "reason": "requirement_changed",
                },
            ],
        },
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=1,
            proposed_by_node_id="oversight-1",
            actor_role="oversight",
        ),
    )

    assert [event.event_type for event in output] == [
        "graph_patch_accepted",
        "node_created",
        "revision_created",
        "node_created",
        "node_created",
        "node_created",
        "appeal_opened",
        "node_authority_changed",
        "node_authority_changed",
        "plan_region_marked_suspect",
    ]
    assert output[1].payload["kind"] == "gate"
    assert output[3].payload["kind"] == "worker"
    assert output[4].payload["kind"] == "verifier"
    assert output[5].payload["kind"] == "appeal"
    assert output[5].payload["attempt_number"] == 1
    assert output[5].payload["max_attempts"] == 3
    assert output[2].payload["worker_node"] == output[3].payload
    assert output[2].payload["verifier_node"] == output[4].payload
    assert all(
        event.payload["patch_id"] == "patch-v1"
        for event in output
        if event.event_type in {"node_created", "edge_created"}
    )
    assert output[7].payload["resource_claims"] == [{"mode": "read", "scope": "repo"}]
    assert output[8].payload["allowed_actions"] == ["submit_records"]


def test_reliable_plan_revision_attempt_receives_controller_owned_assignments() -> None:
    base_assignment = {
        "runner_type": "codex_server",
        "model": "gpt-5.6-luna",
        "profile": "coder",
    }
    carrier = reliable_plan_assignment_carrier(
        skeleton_id="reliable-plan-fff4f6b7-v1",
        selected_runner_type="codex_server",
        arm={
            "arm_id": "luna-work-sol-verification",
            "planner": {**base_assignment, "model": "gpt-5.6-sol", "profile": "architect"},
            "discovery_worker": {**base_assignment, "profile": "summarizer"},
            "implementation_worker": base_assignment,
            "correction_worker": base_assignment,
            "verifier": {**base_assignment, "model": "gpt-5.6-sol"},
            "successor_planner": {**base_assignment, "profile": "architect"},
        },
    )
    declaration = {
        "record_id": "schema-plan-v1",
        "record_kind": "graph_record",
        "record_type": "semantic_schema_declaration",
        "schema_version": 1,
        "producer_node_id": "routine-snapshot",
        "port": "semantic_schema_declaration",
        "schema": "SemanticSchemaDeclaration",
        "value": {
            "schema_id": "ordered-batch-plan",
            "version": 1,
            "semantic_role": "implementation_plan",
            "json_schema": {
                "type": "object",
                "required": ["batches"],
                "properties": {
                    "batches": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["batch_id"],
                            "properties": {"batch_id": {"type": "string"}},
                            "additionalProperties": False,
                        },
                    }
                },
                "additionalProperties": False,
            },
            "authority": "routine_snapshot",
        },
    }
    accepted_plan = {
        "record_id": "accepted-plan",
        "record_kind": "graph_record",
        "record_type": "semantic_artifact",
        "schema_version": 1,
        "producer_node_id": "worker-discovery",
        "producer_port": "semantic_artifact",
        "port": "semantic_artifact",
        "schema": "SemanticArtifact",
        "value": {
            "semantic_role": "implementation_plan",
            "schema_id": "ordered-batch-plan",
            "schema_version": 1,
            "content": {"batches": [{"batch_id": "batch-1"}]},
            "provenance": {"source": "discovery"},
            "source_record_ids": [],
            "requirement_ids": ["requirement-1"],
            "task_region_id": "discovery",
            "validation_status": "validated",
            "authority_status": "accepted",
        },
    }
    failed_report = {
        "record_id": "plan-verification-failed",
        "record_kind": "verification",
        "record_type": "verification_report",
        "producer_node_id": "verifier-plan",
        "port": "verification_report",
        "schema": "VerificationReport",
        "candidate_id": "accepted-plan",
        "candidate_record_id": "accepted-plan",
        "candidate_record_ids": ["accepted-plan"],
        "task_region_id": "plan-verification",
        "outcome": "failed",
        "value": {"outcome": "failed", "grades": []},
        "evaluated_record_ids": ["accepted-plan", "requirement-1"],
    }
    events = [
        _event(
            "node_created",
            {"node_id": "routine-snapshot", "kind": "artifact", "state": "completed"},
            0,
        ),
        _event("output_record_accepted", declaration, 1),
        _event(
            "node_created",
            {"node_id": "requirement-1", "kind": "requirement", "state": "completed"},
            2,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "requirement-1",
                "record_kind": "graph_record",
                "record_type": "requirement_record",
                "producer_node_id": "requirement-1",
                "port": "requirement",
                "schema": "RequirementRecord",
                "value": {"id": "REQ-1", "text": "Required behavior", "must": True},
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-discovery",
                "kind": "worker",
                "role": "discovery",
                "state": "completed",
                "semantic_stage": "discovery",
                "access_mode": "read_only",
                "effect_contract": "read_only_semantic",
                "semantic_schema_id": "ordered-batch-plan",
                "semantic_schema_version": 1,
            },
            4,
        ),
        _event("output_record_accepted", accepted_plan, 5),
        _event(
            "node_created",
            {
                "node_id": "verifier-plan",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "semantic_stage": "plan_verification",
                "semantic_schema_id": "ordered-batch-plan",
                "semantic_schema_version": 1,
            },
            6,
        ),
        _event("output_record_accepted", failed_report, 7),
        _event(
            "node_created",
            {
                "node_id": "planner-revision",
                "kind": "planner",
                "role": "planner",
                "state": "running",
                "reliable_plan_skeleton_id": carrier.skeleton_id,
                "reliable_plan_assignment_carrier": carrier.model_dump(mode="json"),
            },
            8,
        ),
    ]
    hostile_assignment = {
        "reliable_plan_assignment_carrier": {"agent": "supplied"},
        "reliable_plan_assignment_role": "verifier",
        "reliable_plan_selected_runner_type": "cli_subprocess",
        "runner_model_override": "hostile-model",
        "profile": "architect",
    }

    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "reliable-revision",
            "base_graph_position": 8,
            "ops": [
                {
                    "op": "create_revision_attempt",
                    "task_region_id": "plan-revision",
                    "failed_candidate_id": "accepted-plan",
                    "worker_node": {
                        "node_id": "worker-revision-batch-1",
                        "kind": "worker",
                        "role": "fixer",
                        "semantic_stage": "agent-supplied-stage",
                        "state": "planned",
                        "task_region_id": "plan-revision",
                        "candidate_id": "revised-plan",
                        "failed_candidate_id": "accepted-plan",
                        "recovery_of_record_id": "accepted-plan",
                        "objective": "Produce the corrected candidate.",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "semantic_schema_id": "ordered-batch-plan",
                        "semantic_schema_version": 1,
                        "bound_requirement_ids": ["REQ-1"],
                        "acceptance": ["candidate resolves the failed requirement"],
                        "outputs": [
                            {
                                "port": "candidate",
                                "direction": "output",
                                "schema": "ImplementationCandidate",
                                "required": True,
                            },
                            {
                                "port": "semantic_artifact",
                                "direction": "output",
                                "schema": "SemanticArtifact",
                                "required": True,
                            },
                        ],
                        **hostile_assignment,
                    },
                    "verifier_node": {
                        "node_id": "verifier-revision-batch-1",
                        "kind": "verifier",
                        "role": "verifier",
                        "state": "planned",
                        "task_region_id": "plan-revision",
                        "failed_candidate_id": "accepted-plan",
                        **hostile_assignment,
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": "failed-report-to-revision",
                    "from_node_id": "verifier-plan",
                    "from_port": "verification_report",
                    "to_node_id": "worker-revision-batch-1",
                    "to_port": "verification_report",
                    "required": True,
                    "dependency_type": "input_binding",
                    "accepted_record_selector": {
                        "record_id": "plan-verification-failed",
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                        "outcome": "failed",
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": "revision-candidate-to-verifier",
                    "from_node_id": "worker-revision-batch-1",
                    "from_port": "candidate",
                    "to_node_id": "verifier-revision-batch-1",
                    "to_port": "candidate_under_test",
                    "required": True,
                    "dependency_type": "input_binding",
                    "accepted_record_selector": {
                        "record_type": "candidate",
                        "schema": "ImplementationCandidate",
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": "revision-artifact-to-verifier",
                    "from_node_id": "worker-revision-batch-1",
                    "from_port": "semantic_artifact",
                    "to_node_id": "verifier-revision-batch-1",
                    "to_port": "semantic_artifact",
                    "required": True,
                    "dependency_type": "input_binding",
                    "accepted_record_selector": {
                        "record_type": "semantic_artifact",
                        "schema": "SemanticArtifact",
                        "semantic_schema_id": "ordered-batch-plan",
                        "semantic_schema_version": 1,
                    },
                },
            ],
        },
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=8,
            proposed_by_node_id="planner-revision",
            actor_role="planner",
        ),
    )

    assert [event.event_type for event in output] == [
        "graph_patch_accepted",
        "revision_created",
        "node_created",
        "node_created",
        "edge_created",
        "input_bound",
        "edge_created",
        "edge_created",
    ], output[0].payload.get("reason")
    worker = output[2].payload
    verifier = output[3].payload
    assert (
        worker["reliable_plan_assignment_role"],
        worker["runner_model_override"],
        worker["profile"],
    ) == ("correction_worker", "gpt-5.6-luna", "coder")
    assert worker["semantic_stage"] == "corrective_work"
    assert (
        verifier["reliable_plan_assignment_role"],
        verifier["runner_model_override"],
        verifier["profile"],
    ) == ("verifier", "gpt-5.6-sol", "coder")
    for assigned in (worker, verifier):
        assert assigned["reliable_plan_assignment_carrier"] == carrier.model_dump(mode="json")
        assert assigned["reliable_plan_selected_runner_type"] == "codex_server"
    assert output[1].payload["worker_node"] == worker
    assert output[1].payload["verifier_node"] == verifier

    replayed = _project([*events, *output])
    restored = projection_from_checkpoint(projection_to_checkpoint(replayed, position=8))
    for node_id, expected in (
        ("worker-revision-batch-1", worker),
        ("verifier-revision-batch-1", verifier),
    ):
        replayed_payload = node_payload_view(replayed, node_id)
        restored_payload = node_payload_view(restored, node_id)
        assert replayed_payload is not None
        assert restored_payload is not None
        for field_name in (
            "reliable_plan_assignment_carrier",
            "reliable_plan_assignment_role",
            "reliable_plan_selected_runner_type",
            "runner_model_override",
            "profile",
        ):
            assert replayed_payload[field_name] == expected[field_name]
            assert restored_payload[field_name] == expected[field_name]
        if node_id == "worker-revision-batch-1":
            assert replayed_payload["semantic_stage"] == "corrective_work"
            assert restored_payload["semantic_stage"] == "corrective_work"


def test_reliable_plan_revision_attempt_rejects_invalid_embedded_role_atomically() -> None:
    assignment = {
        "runner_type": "codex_server",
        "model": "gpt-5.6-luna",
        "profile": "coder",
    }
    carrier = reliable_plan_assignment_carrier(
        skeleton_id="reliable-plan-fff4f6b7-v1",
        selected_runner_type="codex_server",
        arm={
            "arm_id": "bounded",
            "planner": {**assignment, "profile": "architect"},
            "discovery_worker": assignment,
            "implementation_worker": assignment,
            "correction_worker": assignment,
            "verifier": assignment,
            "successor_planner": {**assignment, "profile": "architect"},
        },
    )
    events = [
        _event(
            "node_created",
            {
                "node_id": "planner-revision",
                "kind": "planner",
                "role": "planner",
                "state": "running",
                "reliable_plan_skeleton_id": carrier.skeleton_id,
                "reliable_plan_assignment_carrier": carrier.model_dump(mode="json"),
            },
            0,
        )
    ]

    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "ambiguous-reliable-revision",
            "base_graph_position": 8,
            "ops": [
                {
                    "op": "create_revision_attempt",
                    "task_region_id": "batch-1",
                    "failed_candidate_id": "candidate-batch-1",
                    "worker_node": {
                        "node_id": "invalid-revision-planner",
                        "kind": "planner",
                        "role": "planner",
                        "state": "planned",
                    },
                    "verifier_node": {
                        "node_id": "verifier-never-created",
                        "kind": "verifier",
                        "role": "verifier",
                        "state": "planned",
                    },
                }
            ],
        },
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=8,
            proposed_by_node_id="planner-revision",
            actor_role="planner",
        ),
    )

    assert [event.event_type for event in output] == ["graph_patch_rejected"]
    assert output[0].payload["reason"] == (
        "create_revision_attempt worker_node must have kind worker"
    )


def test_patch_reject_emits_rejection() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-1",
            "base_graph_position": -1,
            "ops": [{"op": "create_gate", "predecessor_node_ids": ["worker-1"]}],
        },
    )

    assert output[0].event_type == "graph_patch_rejected"
    assert "cannot perform create_gate" in output[0].payload["reason"]
    assert output[0].payload["patch_id"] == "patch-1"
    assert output[0].payload["proposed_by_node_id"] == "planner-1"
    assert output[0].payload["actor_role"] == "planner"
    assert output[0].payload["base_graph_position"] == -1


def test_mixed_valid_and_invalid_concrete_port_patch_rejects_atomically_with_diagnostics() -> None:
    events = [
        _event(
            "node_created",
            {"node_id": "planner-1", "kind": "planner", "role": "planner", "state": "leased"},
            0,
        ),
        _event(
            "node_created",
            {
                "node_id": "requirement-1",
                "kind": "requirement",
                "role": "requirement",
                "state": "completed",
                "outputs": [
                    {"port": "requirement", "direction": "output", "schema": "Requirement"}
                ],
            },
            1,
        ),
    ]
    output = _apply(
        events,
        "submit_patch",
        {
            "patch_id": "patch-mixed-port-failure",
            "base_graph_position": 1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {"node_id": "valid-note", "kind": "artifact", "state": "planned"},
                },
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "discovery-1",
                        "kind": "worker",
                        "role": "discovery",
                        "state": "planned",
                        "objective": "Read the requirement.",
                        "access_mode": "read_only",
                        "effect_contract": "read_only_semantic",
                        "semantic_stage": "discovery",
                        "acceptance": ["requirement read"],
                        "inputs": [
                            {
                                "port": "requirement_1",
                                "direction": "input",
                                "schema": "Requirement",
                                "required": True,
                            }
                        ],
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": "edge-invalid-requirement-record",
                    "from_node_id": "requirement-1",
                    "from_port": "requirement_record",
                    "to_node_id": "discovery-1",
                    "to_port": "requirement_1",
                    "required": True,
                    "accepted_record_selector": {
                        "record_type": "requirement_record",
                        "schema": "Requirement",
                    },
                },
            ],
        },
        PatchCommandContext(
            run_id="run-1",
            current_graph_position=1,
            proposed_by_node_id="planner-1",
            actor_role="planner",
        ),
    )

    assert [event.event_type for event in output] == ["graph_patch_rejected"], output[0].payload
    diagnostics = output[0].payload["diagnostics"]
    assert diagnostics["patch_id"] == "patch-mixed-port-failure"
    assert diagnostics["invariant"] == "edge_concrete_declared_port"
    assert diagnostics["source_node_id"] == "requirement-1"
    assert diagnostics["source_port"] == "requirement_record"
    assert diagnostics["target_node_id"] == "discovery-1"
    assert diagnostics["target_port"] == "requirement_1"
    assert diagnostics["requested_schemas"] == ["Requirement"]
    assert diagnostics["declared_source_schemas"] == []
    assert diagnostics["declared_target_schemas"] == ["Requirement"]
    assert diagnostics["accepted_schemas"] == []
    assert diagnostics["incompatible_schemas"] == ["Requirement"]
    assert not any(
        event.event_type in {"node_created", "edge_created", "node_state_changed", "lease_granted"}
        for event in output
    )


def test_malformed_patch_is_rejected_at_schema_boundary() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-bad",
            "base_graph_position": "not-an-int",
            "ops": [],
        },
    )

    assert output[0].event_type == "command_rejected"
    assert output[0].payload["command_type"] == "submit_patch"
    assert "invalid command payload" in output[0].payload["reason"]
    assert "payload [int_type]" in output[0].payload["reason"]
    assert output[0].payload["diagnostics"] == {
        "error_count": 1,
        "errors": [
            {
                "path": "base_graph_position",
                "code": "int_type",
                "message": "Input must be an integer",
            }
        ],
        "omitted_error_count": 0,
    }


def test_malformed_patch_reports_every_strict_op_error_with_safe_locations() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-bad-ops",
            "base_graph_position": -1,
            "ops": [
                {"op": "create_node", "unexpected": "do-not-persist-this-value"},
                {
                    "op": "set_allowed_actions",
                    "node_id": "worker-1",
                    "allowed_actions": ["submit_records"],
                    "not_a_patch_field": {"secret": "do-not-persist-this-value"},
                },
            ],
        },
    )

    assert output[0].event_type == "command_rejected"
    payload = output[0].payload
    assert (
        "payload [extra_forbidden] at ops[0].unexpected: Extra field is not allowed"
        in payload["reason"]
    )
    assert (
        "payload [extra_forbidden] at ops[1].not_a_patch_field: Extra field is not allowed"
        in payload["reason"]
    )
    assert "do-not-persist-this-value" not in payload["reason"]
    assert payload["diagnostics"] == {
        "error_count": 2,
        "errors": [
            {
                "path": "ops[0].unexpected",
                "code": "extra_forbidden",
                "message": "Extra field is not allowed",
            },
            {
                "path": "ops[1].not_a_patch_field",
                "code": "extra_forbidden",
                "message": "Extra field is not allowed",
            },
        ],
        "omitted_error_count": 0,
    }


def test_malformed_patch_reports_object_type_for_node_payload() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-bad-node",
            "base_graph_position": -1,
            "ops": [{"op": "create_node", "node": 5}],
        },
    )

    assert (
        "payload [dict_type] at ops[0].node: Input must be an object" in output[0].payload["reason"]
    )


def test_submit_patch_rejects_oversized_direct_operation_list_deterministically() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "patch-too-many-ops",
            "base_graph_position": -1,
            "ops": [{"op": "create_node"} for _ in range(201)],
        },
    )

    assert output[0].event_type == "command_rejected"
    assert output[0].payload["diagnostics"] == {
        "error_count": 1,
        "errors": [
            {
                "path": "ops",
                "code": "too_long",
                "message": "Input exceeds the maximum allowed length",
            }
        ],
        "omitted_error_count": 0,
    }


def test_seed_compiled_events_accepts_topology_and_controller_records_for_empty_run() -> None:
    seed_events = [
        _event("node_created", {"node_id": "root", "kind": "root", "state": "completed"}, 0),
        _event(
            "output_record_accepted",
            {
                "record_id": "run-context",
                "record_kind": "graph_record",
                "record_type": "run_context",
                "producer_node_id": "root",
                "port": "run_context",
                "schema": "RunContext",
                "value": {"routine_id": "routine-1", "routine_name": "Routine"},
            },
            1,
        ),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "planned"},
            2,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-1",
                "from_node_id": "root",
                "from_port": "snapshot",
                "to_node_id": "worker-1",
                "to_port": "routine_snapshot",
                "required": True,
            },
            3,
        ),
        _event(
            "input_bound",
            {"edge_id": "edge-1", "to_node_id": "worker-1", "to_port": "routine_snapshot"},
            4,
        ),
    ]

    output = _apply([], "seed_compiled_events", {"events": seed_events})

    assert output == seed_events


def test_seed_compiled_events_rejects_already_seeded_run() -> None:
    events = [_event("node_created", {"node_id": "root", "kind": "root", "state": "completed"}, 0)]

    output = _apply(events, "seed_compiled_events", {"events": events})

    assert output[0].event_type == "command_rejected"
    assert output[0].payload["reason"] == "run topology already seeded"


def test_schedule_tick_grants_leases() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "state": "ready",
                "resource_claims": [{"mode": "read", "scope": "repo", "paths": ["src/a.py"]}],
            },
            1,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [event.event_type for event in output] == [
        "node_ready",
        "lease_granted",
        "node_state_changed",
    ]
    assert output[1].payload["node_id"] == "worker-1"


def test_schedule_tick_mismatched_cache_authority_does_not_starve_ready_node() -> None:
    authority_hash = cache_authority_hash(LEGACY_CACHE_AUTHORITY_V1)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "routine-snapshot", "kind": "artifact", "state": "completed"},
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "routine-1",
                    "name": "Routine 1",
                    "content_hash": "hash-routine-1",
                    "step_count": 1,
                    "task_count": 2,
                    "cache_authority_version": "cache-authority-v1",
                    "cache_authority_preimage": canonicalize_cache_authority(
                        LEGACY_CACHE_AUTHORITY_V1
                    ),
                    "cache_authority_hash": authority_hash,
                },
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "stale-worker",
                "kind": "worker",
                "state": "ready",
                "cache_authority_hash": "stale-authority",
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "healthy-worker",
                "kind": "worker",
                "state": "ready",
                "cache_authority_hash": authority_hash,
            },
            4,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0", "max_grants": 1})

    assert [
        event.payload["node_id"] for event in output if event.event_type == "lease_granted"
    ] == ["healthy-worker"]
    assert any(
        event.event_type == "node_deferred"
        and event.payload["node_id"] == "stale-worker"
        and event.payload["reason"] == "cache_authority_mismatch"
        for event in output
    )


def test_schedule_tick_uses_batch_identity_when_verification_ports_are_reordered() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "verify-alpha",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "declared_batch_id": "alpha",
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "verify-beta",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "declared_batch_id": "beta",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-next",
                "kind": "worker",
                "role": "builder",
                "state": "planned",
                "preconditions": ["declared batch alpha passed"],
                "base_snapshot_selection": "run_baseline",
            },
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-beta-first",
                "from_node_id": "verify-beta",
                "from_port": "verification_report",
                "to_node_id": "worker-next",
                "to_port": "dependency_verification_1",
                "required": False,
            },
            4,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-alpha-second",
                "from_node_id": "verify-alpha",
                "from_port": "verification_report",
                "to_node_id": "worker-next",
                "to_port": "dependency_verification_2",
                "required": False,
            },
            5,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-alpha-second",
                "to_node_id": "worker-next",
                "to_port": "dependency_verification_2",
                "record_ids": ["verification-alpha"],
                "bound_at_position": 5,
            },
            6,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert not any(
        event.event_type == "node_deferred"
        and event.payload.get("reason") == "precondition_failed:declared batch alpha passed"
        for event in output
    )
    assert any(
        event.event_type == "lease_granted" and event.payload.get("node_id") == "worker-next"
        for event in output
    )


def test_schedule_tick_increments_generation_for_same_node_successor() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "ready"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-old",
                "generation": 1,
                "execution_id": "exec-old",
                "base_snapshot_id": "S0",
            },
            2,
        ),
        _event(
            "lease_revoked",
            {
                "node_id": "worker-1",
                "lease_id": "lease-old",
                "generation": 1,
                "reason": "runner_recovered",
            },
            3,
        ),
        _event(
            "node_state_changed",
            {"node_id": "worker-1", "new_state": "ready", "trigger": "runtime_retry"},
            4,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    granted = next(event for event in output if event.event_type == "lease_granted")
    assert granted.payload["generation"] == 2


def test_schedule_tick_path_in_scope_write_claim_blocks_overlapping_path() -> None:
    """A normalized path-in-scope write claim still conflicts with overlapping requests.

    Regression coverage for the Part A normalization changing scheduling-conflict
    semantics: before the fix, a claim shaped ``{"mode": "write", "scope": "<path>"}``
    with no ``paths`` was treated by ``_paths_overlap`` as conflicting with *everything*
    (empty paths list = overlaps all). After normalization it has a real paths entry, so
    it must still conflict with genuinely overlapping paths...
    """
    events = [
        *_active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "src/orchestrator/graph"}]
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-2",
                "kind": "worker",
                "state": "ready",
                "resource_claims": [
                    {
                        "mode": "write",
                        "scope": "repo",
                        "paths": ["src/orchestrator/graph/scheduler.py"],
                    }
                ],
            },
            3,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert "lease_granted" not in [event.event_type for event in output]


def test_schedule_tick_path_in_scope_write_claim_allows_disjoint_path() -> None:
    """...but must no longer conflict with genuinely disjoint paths."""
    events = [
        *_active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "src/orchestrator/graph"}]
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-2",
                "kind": "worker",
                "state": "ready",
                "resource_claims": [
                    {"mode": "write", "scope": "repo", "paths": ["docs/readme.md"]}
                ],
            },
            3,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    granted_node_ids = [
        event.payload["node_id"] for event in output if event.event_type == "lease_granted"
    ]
    assert granted_node_ids == ["worker-2"]


@pytest.mark.parametrize("consumer_kind", ["check", "verifier"])
def test_candidate_bound_claim_only_exempts_isolated_checks_against_active_write(
    consumer_kind: str,
) -> None:
    events = [
        *_active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "repo", "paths": ["src/app.py"]}]
        ),
        _event(
            "node_created",
            {"node_id": "producer", "kind": "worker", "state": "completed"},
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-1",
                "kind": consumer_kind,
                "state": "ready",
                "command_definition": {"cmd": "true"},
                "base_snapshot_selection": "candidate_under_test",
                "resource_claims": [{"mode": "read", "scope": "repo", "paths": ["src/app.py"]}],
            },
            4,
        ),
        _event(
            "file_state_accepted",
            {
                "record_id": "file-state-1",
                "producer_node_id": "producer",
                "snapshot_id": "snapshot-1",
                "base_snapshot_id": "S0",
                "candidate_id": "candidate-1",
                "verdict": "captured",
                "git": {
                    "ref": "refs/orchestrator/snapshots/snapshot-1",
                    "commit_sha": "a" * 40,
                    "tree_sha": "b" * 40,
                },
            },
            5,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_type": "candidate",
                "producer_node_id": "producer",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "file_state_record_ids": ["file-state-1"],
                "value": {"summary": "snapshot candidate"},
            },
            6,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "check-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            7,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    grants = [event for event in output if event.event_type == "lease_granted"]
    if consumer_kind == "verifier":
        assert grants == []
        assert any(
            event.event_type == "node_deferred" and event.payload["reason"] == "resource_conflict"
            for event in output
        )
        return
    assert grants, output
    grant = grants[0]
    assert grant.payload["node_id"] == "check-1"
    assert grant.payload["resource_claims"] == [
        {
            "mode": "read",
            "scope": "repo",
            "paths": ["src/app.py"],
            "snapshot_id": "snapshot-1",
            "external_resource_key": None,
        }
    ]
    projected = _project([*events, *output])
    assert leases_view(projected)[grant.payload["lease_id"]].resource_claims[0].snapshot_id == (
        "snapshot-1"
    )
    restored = projection_from_checkpoint(projection_to_checkpoint(projected))
    assert leases_view(restored)[grant.payload["lease_id"]].resource_claims[0].snapshot_id == (
        "snapshot-1"
    )

    missing_commit_events = [
        _event(
            "file_state_accepted",
            {
                **event.payload,
                "git": {"ref": "refs/orchestrator/snapshots/snapshot-1"},
            },
            event.position,
        )
        if event.event_type == "file_state_accepted"
        else event
        for event in events
    ]
    missing_commit_output = _apply(
        missing_commit_events, "schedule_tick", {"base_snapshot_id": "S0"}
    )
    assert not any(event.event_type == "lease_granted" for event in missing_commit_output)


def test_live_verifier_claim_conflicts_even_when_snapshot_id_is_supplied() -> None:
    events = [
        *_active_lease_events_with_resource_claims(
            [{"mode": "write", "scope": "repo", "paths": ["src/app.py"]}]
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-1",
                "kind": "verifier",
                "state": "ready",
                "resource_claims": [
                    {
                        "mode": "read",
                        "scope": "repo",
                        "paths": ["src/app.py"],
                        "snapshot_id": "snapshot-forged",
                    }
                ],
            },
            3,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert not any(event.event_type == "lease_granted" for event in output)


def test_reconcile_recovers_quiescent_graph_after_failed_required_check() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "routine-1",
                    "name": "Routine 1",
                    "content_hash": "hash-routine-1",
                    "step_count": 1,
                    "task_count": 1,
                },
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-r1",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-r1-final",
                "candidate_id": "candidate-r1",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-r1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-r1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-r1",
                "task_region_id": "region-r1-final",
                "value": {"summary": "candidate under final check"},
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
            },
            5,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-r1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant-r1",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "candidate_id": "candidate-r1",
                "attempt_number": 1,
                "value": {
                    "status": "failed",
                    "classification": "tool_unavailable",
                    "command_id": "final-invariant",
                    "command_text": "check",
                    "command": {"cmd": "check"},
                    "worktree_path": ".",
                    "base_snapshot_id": "S0",
                    "execution_id": "exec-check-r1",
                    "exit_code": 127,
                    "duration_ms": 1,
                    "stdout_tail": "",
                    "stderr_tail": "not found",
                    "stdout_truncated": False,
                    "stderr_truncated": False,
                    "timeout_seconds": 60,
                    "environment_policy": {},
                },
            },
            6,
        ),
    ]

    assert project_task_states(events) == {"region-r1-final": "blocked_environment"}

    output = _apply_from_checkpoint(events, "reconcile", {})

    assert [event.event_type for event in output] == [
        "node_created",
        "edge_created",
        "input_bound",
        "edge_created",
        "input_bound",
    ]
    recovery_node = output[0].payload
    assert recovery_node["node_id"] == "planner-recover-check-result-r1"
    assert recovery_node["kind"] == "planner"
    assert recovery_node["role"] == "gap_planner"
    assert recovery_node["recovery_reason"] == "failed_required_check"
    assert output[2].payload["to_port"] == "verification_evidence"
    assert output[2].payload["record_ids"] == ["check-result-r1"]
    assert output[4].payload["to_port"] == "routine_snapshot"
    assert output[4].payload["record_ids"] == ["routine-snapshot-record"]

    next_output = _apply(events + output, "schedule_tick", {})

    assert any(
        event.event_type == "lease_granted"
        and event.payload["node_id"] == "planner-recover-check-result-r1"
        and event.payload["base_snapshot_id"] == "routine-snapshot-record"
        for event in next_output
    )


def test_passed_plan_verification_accepts_separate_semantic_discovery_region() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-discovery",
                "kind": "worker",
                "role": "discovery",
                "state": "completed",
                "task_region_id": "plan-discovery",
                "semantic_stage": "discovery",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "accepted-plan",
                "record_kind": "graph_record",
                "record_type": "semantic_artifact",
                "producer_node_id": "worker-discovery",
                "port": "semantic_artifact",
                "schema": "SemanticArtifact",
                "value": {
                    "semantic_role": "implementation_plan",
                    "schema_id": "ordered-batch-plan",
                    "schema_version": 1,
                    "content": {"batches": [{"batch_id": "batch-1"}]},
                    "provenance": {"source": "discovery"},
                    "source_record_ids": [],
                    "requirement_ids": ["requirement-1"],
                    "task_region_id": "plan-discovery",
                    "validation_status": "validated",
                    "authority_status": "accepted",
                },
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-plan",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "plan-verification",
                "semantic_stage": "plan_verification",
            },
            3,
        ),
        _event(
            "input_bound",
            {
                "to_node_id": "verifier-plan",
                "to_port": "semantic_artifact",
                "record_ids": ["accepted-plan"],
            },
            4,
        ),
        _event(
            "verification_passed",
            {
                "node_id": "verifier-plan",
                "verifier_node_id": "verifier-plan",
                "candidate_id": "accepted-plan",
                "task_region_id": "plan-verification",
                "record_id": "verification-plan",
                "outcome": "passed",
                "value": {"outcome": "passed", "grades": []},
            },
            5,
        ),
    ]

    assert project_task_states(events) == {
        "plan-discovery": "accepted",
        "plan-verification": "accepted",
    }
    assert not any(
        blocker["kind"] == "task_not_accepted"
        for blocker in project_final_invariant_blockers(events)
    )


def test_running_final_gate_does_not_block_its_accepted_task_region() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "verifier-final-audit",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "successor-region",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-final-audit",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-final-audit",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-final",
                "outcome": "passed",
                "value": {"outcome": "passed", "grades": []},
            },
            2,
        ),
        _event(
            "verification_passed",
            {
                "node_id": "verifier-final-audit",
                "verifier_node_id": "verifier-final-audit",
                "candidate_id": "candidate-final",
                "record_id": "verification-final-audit",
                "outcome": "passed",
                "task_region_id": "successor-region",
                "value": {"outcome": "passed", "grades": []},
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "final-gate",
                "kind": "final_gate",
                "role": "final_gate",
                "state": "running",
                "task_region_id": "successor-region",
            },
            4,
        ),
    ]

    assert project_task_states(events)["successor-region"] == "accepted"
    assert not any(
        blocker.get("task_region_id") == "successor-region"
        and blocker["kind"] == "task_not_accepted"
        for blocker in project_final_invariant_blockers(events)
    )


def test_reconcile_recovers_runtime_failed_check_without_check_result() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "routine-1",
                    "name": "Routine 1",
                    "content_hash": "hash-routine-1",
                    "step_count": 1,
                    "task_count": 1,
                },
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-runtime-failed",
                "kind": "check",
                "role": "invariant_gate",
                "state": "failed",
                "task_region_id": "region-r1-final",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "failure-check-runtime-failed",
                "record_type": "failure_record",
                "record_kind": "graph_record",
                "schema": "FailureRecord",
                "producer_node_id": "check-runtime-failed",
                "port": "failure_record",
                "task_region_id": "region-r1-final",
                "value": {
                    "failed_node_id": "check-runtime-failed",
                    "phase": "runtime",
                    "error_class": "runtime_configuration_error",
                    "retryable": False,
                    "reason": "check node missing command_definition",
                },
            },
            4,
        ),
    ]

    assert project_task_states(events) == {"region-r1-final": "pending"}

    output = _apply_from_checkpoint(events, "reconcile", {})

    assert [event.event_type for event in output] == [
        "node_created",
        "edge_created",
        "input_bound",
        "edge_created",
        "input_bound",
    ]
    recovery_node = output[0].payload
    assert recovery_node["node_id"] == "planner-recover-failure-check-runtime-failed"
    assert recovery_node["recovery_reason"] == "failed_required_check"
    evidence_edge = output[1].payload
    assert evidence_edge["from_node_id"] == "check-runtime-failed"
    assert evidence_edge["from_port"] == "failure_record"
    assert evidence_edge["accepted_record_selector"] == {
        "record_type": "failure_record",
        "schema": "FailureRecord",
    }
    assert output[2].payload["to_port"] == "verification_evidence"
    assert output[2].payload["record_ids"] == ["failure-check-runtime-failed"]

    recovered_events = [
        *events,
        *output,
        _event(
            "node_retired",
            {"node_id": "check-runtime-failed", "reason": "recovered_runtime_failure"},
            5,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-runtime-failed-retry",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            6,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-runtime-failed-retry",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-runtime-failed-retry",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "status": "passed",
                "value": {"status": "passed"},
            },
            7,
        ),
    ]

    recovered_task_states = project_task_states(recovered_events)
    assert recovered_task_states["region-r1-final"] == "accepted"


def test_schedule_tick_does_not_repair_failed_required_check() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "routine-1",
                    "name": "Routine 1",
                    "content_hash": "hash-routine-1",
                    "step_count": 1,
                    "task_count": 1,
                },
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-r1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant-r1",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "status": "failed",
            },
            4,
        ),
    ]

    output = _apply(events, "schedule_tick", {})

    assert output == []


def test_reconcile_is_idempotent_and_rejects_terminal_runs() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "routine-1",
                    "name": "Routine 1",
                    "content_hash": "hash-routine-1",
                    "step_count": 1,
                    "task_count": 1,
                },
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-r1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant-r1",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "status": "failed",
            },
            4,
        ),
    ]

    output = _apply(events, "reconcile", {})
    second_output = _apply([*events, *output], "reconcile", {})
    terminal_output = _apply(
        [_event("run_lifecycle_changed", {"to_state": "completed"}, 0)],
        "reconcile",
        {},
    )

    assert any(event.event_type == "node_created" for event in output)
    assert second_output == []
    assert [event.event_type for event in terminal_output] == ["command_rejected"]
    assert terminal_output[0].payload["command_type"] == "reconcile"
    assert terminal_output[0].payload["reason"] == "terminal run: completed"


def test_callback_check_result_emits_scoped_failed_check_recovery() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "routine_snapshot",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "running",
                "task_region_id": "region-r1-final",
            },
            3,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "check-final-invariant-r1",
                "lease_id": "lease-check",
                "generation": 1,
                "execution_id": "exec-check",
                "base_snapshot_id": "routine-snapshot-record",
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="check-final-invariant-r1",
            execution_id="exec-check",
            lease_id="lease-check",
            base_snapshot_id="routine-snapshot-record",
            observed_graph_position=4,
            payload={
                "payload_hash": "hash-check",
                "output_records": [
                    {
                        "record_id": "check-result-r1",
                        "record_kind": "output",
                        "record_type": "check_result",
                        "producer_node_id": "check-final-invariant-r1",
                        "port": "check_result",
                        "schema": "CheckResult",
                        "candidate_id": "candidate-1",
                        "task_region_id": "region-r1-final",
                        "attempt_number": 1,
                        "value": {
                            "status": "failed",
                            "classification": "failed",
                            "command_id": "unit-check",
                            "command_binding": None,
                            "command_text": "unit check",
                            "command": {"id": "unit-check", "argv": ["false"]},
                            "worktree_path": "/tmp/worktree",
                            "base_snapshot_id": "routine-snapshot-record",
                            "execution_id": "exec-check",
                            "exit_code": 1,
                            "duration_ms": 1,
                            "stdout_tail": "",
                            "stderr_tail": "failed",
                            "stdout_truncated": False,
                            "stderr_truncated": False,
                            "timeout_seconds": 60,
                            "environment_policy": {
                                "cwd": "/tmp/worktree",
                                "env": "inherited",
                                "shell": False,
                            },
                        },
                    }
                ],
            },
        ),
    )

    assert any(
        event.event_type == "node_created"
        and event.payload["node_id"] == "planner-recover-check-result-r1"
        for event in output
    )
    assert any(
        event.event_type == "input_bound"
        and event.payload["to_port"] == "verification_evidence"
        and event.payload["record_ids"] == ["check-result-r1"]
        for event in output
    )


def test_schedule_tick_does_not_duplicate_existing_failed_check_recovery() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "routine_snapshot",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-r1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant-r1",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "status": "failed",
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-gap-existing",
                "kind": "planner",
                "role": "gap_planner",
                "state": "completed",
                "task_region_id": "region-r1-gap",
            },
            5,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-existing-gap",
                "from_node_id": "check-final-invariant-r1",
                "from_port": "check_result",
                "to_node_id": "planner-gap-existing",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                },
            },
            6,
        ),
    ]

    output = _apply(events, "schedule_tick", {})

    assert output == []


def test_reconcile_fails_after_no_successor_failed_check_recovery() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-r1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant-r1",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "status": "failed",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-recover-check-result-r1",
                "kind": "planner",
                "role": "gap_planner",
                "state": "completed",
                "task_region_id": "recovery-region-r1-final",
                "recovery_reason": "failed_required_check",
                "recovery_of_node_id": "check-final-invariant-r1",
                "recovery_of_record_id": "check-result-r1",
            },
            3,
        ),
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-no-safe-mutation",
                "proposed_by_node_id": "planner-recover-check-result-r1",
                "successor_planner_node_ids": [],
            },
            4,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert [event.event_type for event in output] == ["run_lifecycle_changed"]
    assert output[0].payload["to_state"] == "failed"
    assert output[0].payload["trigger"] == "recovery_planner_no_successor"
    assert output[0].payload["node_id"] == "planner-recover-check-result-r1"
    assert output[0].payload["patch_id"] == "patch-no-safe-mutation"
    assert output[0].payload["recovery_of_record_id"] == "check-result-r1"

    # The same recovery evidence may be observed after a stop wins. Repair
    # must re-read canonical graph state and leave the newer lifecycle alone.
    for stale_state in ("paused", "cancelled", "completed"):
        stale_events = [
            *events,
            _event("run_lifecycle_changed", {"to_state": stale_state}, 5),
        ]
        assert not any(
            event.event_type == "run_lifecycle_changed"
            for event in _apply(stale_events, "reconcile", {})
        )


def test_reconcile_does_not_fail_after_environment_no_successor_recovery() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-r1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant-r1",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "value": {
                    "status": "failed",
                    "classification": "tool_unavailable",
                    "command_text": "npm --prefix ui test -- RunEvidenceDigest",
                    "stderr_tail": "sh: vitest: command not found",
                    "exit_code": 127,
                },
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-recover-check-result-r1",
                "kind": "planner",
                "role": "gap_planner",
                "state": "completed",
                "task_region_id": "recovery-region-r1-final",
                "recovery_reason": "failed_required_check",
                "recovery_of_node_id": "check-final-invariant-r1",
                "recovery_of_record_id": "check-result-r1",
            },
            3,
        ),
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-no-safe-mutation",
                "proposed_by_node_id": "planner-recover-check-result-r1",
                "successor_planner_node_ids": [],
            },
            4,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert not any(
        event.event_type == "run_lifecycle_changed" and event.payload.get("to_state") == "failed"
        for event in output
    )


def test_lifecycle_resume_reopens_failed_run_for_operator_only() -> None:
    failed_events = [_event("run_lifecycle_changed", {"to_state": "failed"}, 0)]

    # No actor_role: rejected.
    rejected = _apply(failed_events, "resume")
    assert rejected[0].event_type == "command_rejected"
    assert "operator" in rejected[0].payload["reason"]

    # Non-operator actor: rejected.
    rejected_planner = _apply(
        failed_events,
        "resume",
        {},
        GraphCommandContext(
            run_id="run-1",
            current_graph_position=0,
            actor=Actor(kind=ActorKind.HUMAN, role="planner"),
        ),
    )
    assert rejected_planner[0].event_type == "command_rejected"

    # Human/operator actor: failed -> resuming.
    for actor_role in ("human", "operator"):
        reopened = _apply(
            failed_events,
            "resume",
            {},
            GraphCommandContext(
                run_id="run-1",
                current_graph_position=0,
                actor=Actor(kind=ActorKind.HUMAN, role=actor_role),
            ),
        )
        assert reopened[0].event_type == "run_lifecycle_changed"
        assert reopened[0].payload["from_state"] == "failed"
        assert reopened[0].payload["to_state"] == "resuming"

    # Second resume completes the reopen: resuming -> active (ungated).
    resuming_events = [_event("run_lifecycle_changed", {"to_state": "resuming"}, 0)]
    activated = _apply(resuming_events, "resume")
    assert activated[0].event_type == "run_lifecycle_changed"
    assert activated[0].payload["to_state"] == "active"


def test_reconcile_no_successor_skips_recovery_with_executable_successors() -> None:
    # Same shape as test_reconcile_fails_after_no_successor_failed_check_recovery,
    # but the recovery planner's accepted patch wired a corrective worker
    # (executable successor). That is real recovery work, not a dead end, so
    # the sweep must not fail the run (W4 0694df2d regression, 2026-07-04).
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-r1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant-r1",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "status": "failed",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-recover-check-result-r1",
                "kind": "planner",
                "role": "gap_planner",
                "state": "completed",
                "task_region_id": "recovery-region-r1-final",
                "recovery_reason": "failed_required_check",
                "recovery_of_node_id": "check-final-invariant-r1",
                "recovery_of_record_id": "check-result-r1",
            },
            3,
        ),
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-corrective-work",
                "proposed_by_node_id": "planner-recover-check-result-r1",
                "successor_planner_node_ids": [],
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-corrective-1",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "corrective_work_region",
            },
            5,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-gap-to-corrective-worker",
                "from_node_id": "planner-recover-check-result-r1",
                "from_port": "classified_gap",
                "to_node_id": "worker-corrective-1",
                "to_port": "classified_gap",
                "required": True,
            },
            6,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert not any(
        event.event_type == "run_lifecycle_changed" and event.payload.get("to_state") == "failed"
        for event in output
    )

    # Validity control: without the executable successor the same graph is a
    # genuine dead end and the sweep still fails the run.
    dead_end_output = _apply(events[:5], "reconcile", {})
    assert any(
        event.event_type == "run_lifecycle_changed"
        and event.payload.get("to_state") == "failed"
        and event.payload.get("trigger") == "recovery_planner_no_successor"
        for event in dead_end_output
    )


def test_reconcile_no_successor_skips_superseded_failed_verification() -> None:
    # A failed verification whose task region later produced a PASSING
    # candidate is superseded: it must neither trigger the no-successor
    # terminal failure nor count as a current failure needing recovery.
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-a",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-a",
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-a",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "region-a",
            },
            2,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "cand-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-a",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "task_region_id": "region-a",
                "candidate_id": "cand-1",
            },
            3,
        ),
        _event(
            "verification_failed",
            {
                "node_id": "verifier-a",
                "record_id": "vf-1",
                "candidate_id": "cand-1",
                "task_region_id": "region-a",
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-recover-vf-1",
                "kind": "planner",
                "role": "gap_planner",
                "state": "completed",
                "task_region_id": "recovery-region-a",
                "recovery_reason": "failed_verification",
                "recovery_of_node_id": "verifier-a",
                "recovery_of_record_id": "vf-1",
            },
            5,
        ),
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-no-planner-successor",
                "proposed_by_node_id": "planner-recover-vf-1",
                "successor_planner_node_ids": [],
            },
            6,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-a-retry",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "region-a",
            },
            7,
        ),
        _event(
            "verification_passed",
            {
                "node_id": "verifier-a-retry",
                "record_id": "vp-1",
                "candidate_id": "cand-2",
                "task_region_id": "region-a",
            },
            8,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert not any(
        event.event_type == "run_lifecycle_changed" and event.payload.get("to_state") == "failed"
        for event in output
    )

    # Validity control: without the later regional pass, the failed
    # verification is current and its dead-end recovery fails the run.
    dead_end_output = _apply(events[:7], "reconcile", {})
    assert any(
        event.event_type == "run_lifecycle_changed"
        and event.payload.get("to_state") == "failed"
        and event.payload.get("trigger") == "recovery_planner_no_successor"
        for event in dead_end_output
    )


def test_reconcile_does_not_fail_recovered_run_w2_shape() -> None:
    # Regression for run 69ce4f7c (W2, 2026-07-04): failed verification ->
    # kernel recovery planner -> accepted patch with NO successor planner but
    # a corrective worker+verifier -> repair candidate passes -> final
    # invariant check passes -> quiescent tick. The kernel used to emit
    # run_lifecycle_changed active->failed (recovery_planner_no_successor)
    # at event v557 despite the recovery having fully succeeded.
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-impl",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-impl",
            },
            1,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-impl",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "region-impl",
            },
            2,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "cand-impl-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-impl",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "task_region_id": "region-impl",
                "candidate_id": "cand-impl-1",
            },
            3,
        ),
        # The primary verification fails (W2: verification-exec-857f...).
        _event(
            "verification_failed",
            {
                "node_id": "verifier-impl",
                "record_id": "vf-impl-1",
                "candidate_id": "cand-impl-1",
                "task_region_id": "region-impl",
            },
            4,
        ),
        # Kernel-created recovery planner for the failed verification.
        _event(
            "node_created",
            {
                "node_id": "planner-recover-vf-impl-1",
                "kind": "planner",
                "role": "gap_planner",
                "state": "completed",
                "task_region_id": "recovery-region-impl",
                "recovery_reason": "failed_verification",
                "recovery_of_node_id": "verifier-impl",
                "recovery_of_record_id": "vf-impl-1",
            },
            5,
        ),
        # Its accepted patch: no successor planner, but corrective work nodes.
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-source-scope-corrective-v2",
                "proposed_by_node_id": "planner-recover-vf-impl-1",
                "successor_planner_node_ids": [],
            },
            6,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-repair",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "corrective_work_region",
            },
            7,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-repair",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "corrective_work_region",
            },
            8,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-recovery-gap-to-repair-worker",
                "from_node_id": "planner-recover-vf-impl-1",
                "from_port": "classified_gap",
                "to_node_id": "worker-repair",
                "to_port": "classified_gap",
                "required": True,
            },
            9,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-repair-worker-to-verifier",
                "from_node_id": "worker-repair",
                "from_port": "candidate",
                "to_node_id": "verifier-repair",
                "to_port": "candidate_under_test",
                "required": True,
            },
            10,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "cand-repair-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-repair",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "task_region_id": "corrective_work_region",
                "candidate_id": "cand-repair-1",
            },
            11,
        ),
        # The repair candidate passes verification.
        _event(
            "verification_passed",
            {
                "node_id": "verifier-repair",
                "record_id": "vp-repair-1",
                "candidate_id": "cand-repair-1",
                "task_region_id": "corrective_work_region",
            },
            12,
        ),
        # Final invariant check completed with a passing result.
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-final-invariant",
            },
            13,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-final-1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-final-invariant",
                "status": "passed",
                "value": {"status": "passed"},
            },
            14,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert not any(
        event.event_type == "run_lifecycle_changed" and event.payload.get("to_state") == "failed"
        for event in output
    )


def test_reconcile_ignores_retired_failed_check_recovery_target() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "routine_snapshot",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final-invariant-r1",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "region-r1-final",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-r1",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final-invariant-r1",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "region-r1-final",
                "status": "failed",
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-gap-retired",
                "kind": "planner",
                "role": "gap_planner",
                "state": "retired",
                "task_region_id": "region-r1-gap",
            },
            5,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-retired-gap",
                "from_node_id": "check-final-invariant-r1",
                "from_port": "check_result",
                "to_node_id": "planner-gap-retired",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                },
            },
            6,
        ),
    ]

    output = _apply(events, "reconcile", {})

    recovery_node = next(event.payload for event in output if event.event_type == "node_created")
    assert recovery_node["node_id"] == "planner-recover-check-result-r1"
    assert recovery_node["recovery_reason"] == "failed_required_check"


def test_reconcile_creates_gap_planner_for_failed_corrective_verifier() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": {
                    "routine_id": "routine-1",
                    "name": "Routine 1",
                    "content_hash": "hash-routine-1",
                    "step_count": 1,
                    "task_count": 1,
                },
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-corrective",
                "kind": "worker",
                "role": "fixer",
                "state": "completed",
                "task_region_id": "corrective_work_region",
                "candidate_id": "candidate-fix",
                "attempt_number": 2,
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-fix",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-corrective",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-fix",
                "task_region_id": "corrective_work_region",
                "attempt_number": 2,
                "value": {"summary": "corrective candidate"},
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-corrective",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "corrective_work_region",
                "candidate_id": "candidate-fix",
            },
            5,
        ),
        _event(
            "requirement_revision_recorded",
            {
                "requirement_id": "R-1",
                "version_id": "R-1.v1",
                "classification": "initial",
            },
            6,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-passed-old",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-corrective",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-fix",
                "outcome": "passed",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "R-1", "grade": "A"}],
                },
            },
            7,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-fix-failed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-corrective",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-fix",
                "outcome": "failed",
                "value": {
                    "outcome": "failed",
                    "grades": [{"requirement_id": "R-1", "grade": "C"}],
                },
            },
            8,
        ),
        _event(
            "verification_failed",
            {
                "node_id": "verifier-corrective",
                "verifier_node_id": "verifier-corrective",
                "candidate_id": "candidate-fix",
                "outcome": "failed",
                "record_id": "verification-fix-failed",
                "task_region_id": "corrective_work_region",
            },
            9,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "blocked",
                "task_region_id": "final-region",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            10,
        ),
    ]

    assert project_task_states(events)["corrective_work_region"] == "needs_revision"

    output = _apply_from_checkpoint(events, "reconcile", {})

    assert [event.event_type for event in output[:5]] == [
        "node_created",
        "edge_created",
        "input_bound",
        "edge_created",
        "input_bound",
    ]
    recovery_node = output[0].payload
    assert recovery_node["node_id"] == "planner-recover-verification-fix-failed"
    assert recovery_node["role"] == "gap_planner"
    assert recovery_node["recovery_reason"] == "failed_verification"
    assert output[1].payload["accepted_record_selector"] == {
        "record_type": "verification_report",
        "schema": "VerificationReport",
        "outcome": "failed",
    }
    assert output[2].payload["to_port"] == "verification_evidence"
    assert output[2].payload["record_ids"] == ["verification-fix-failed"]
    assert output[4].payload["to_port"] == "routine_snapshot"
    assert output[4].payload["record_ids"] == ["routine-snapshot-record"]

    next_output = _apply(events + output, "schedule_tick", {})

    assert any(
        event.event_type == "lease_granted"
        and event.payload["node_id"] == "planner-recover-verification-fix-failed"
        and event.payload["base_snapshot_id"] == "routine-snapshot-record"
        for event in next_output
    )


def test_schedule_tick_does_not_duplicate_existing_failed_verification_recovery() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "routine_snapshot",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-implementation",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "implementation-region",
                "candidate_id": "candidate-1",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "producer_node_id": "worker-implementation",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "task_region_id": "implementation-region",
                "value": {"summary": "candidate under test"},
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-implementation",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "implementation-region",
                "candidate_id": "candidate-1",
            },
            5,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-implementation-failed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-implementation",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-1",
                "outcome": "failed",
                "value": {
                    "outcome": "failed",
                    "grades": [{"requirement_id": "R-1", "grade": "C"}],
                },
            },
            6,
        ),
        _event(
            "verification_failed",
            {
                "node_id": "verifier-implementation",
                "verifier_node_id": "verifier-implementation",
                "candidate_id": "candidate-1",
                "outcome": "failed",
                "record_id": "verification-implementation-failed",
                "task_region_id": "implementation-region",
            },
            7,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-gap-existing",
                "kind": "planner",
                "role": "gap_planner",
                "state": "completed",
                "task_region_id": "implementation-region",
            },
            8,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-existing-verification-gap",
                "from_node_id": "verifier-implementation",
                "from_port": "verification_report",
                "to_node_id": "planner-gap-existing",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            },
            9,
        ),
    ]

    output = _apply(events, "schedule_tick", {})

    assert output == []


def test_passed_corrective_verifier_releases_final_check_without_recovery() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "routine-snapshot",
                "kind": "artifact",
                "role": "routine_snapshot",
                "state": "completed",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "routine-snapshot-record",
                "record_kind": "routine_snapshot",
                "record_type": "routine_snapshot",
                "producer_node_id": "routine-snapshot",
                "port": "snapshot",
                "schema": "RoutineSnapshot",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-corrective",
                "kind": "worker",
                "role": "fixer",
                "state": "completed",
                "task_region_id": "corrective_work_region",
                "candidate_id": "candidate-fix",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-fix",
                "record_kind": "output",
                "producer_node_id": "worker-corrective",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-fix",
                "task_region_id": "corrective_work_region",
                "value": {"summary": "candidate under test"},
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-corrective",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "corrective_work_region",
                "candidate_id": "candidate-fix",
            },
            5,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "planned",
                "task_region_id": "final-region",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            6,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-corrective-final",
                "from_node_id": "verifier-corrective",
                "from_port": "verification_report",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            },
            7,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-fix-passed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-corrective",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-fix",
                "outcome": "passed",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "R-1", "grade": "A"}],
                },
            },
            8,
        ),
        _event(
            "verification_passed",
            {
                "node_id": "verifier-corrective",
                "verifier_node_id": "verifier-corrective",
                "candidate_id": "candidate-fix",
                "outcome": "passed",
                "record_id": "verification-fix-passed",
                "task_region_id": "corrective_work_region",
            },
            9,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-corrective-final",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "record_ids": ["verification-fix-passed"],
            },
            10,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert not any(
        event.event_type == "node_created"
        and event.payload.get("recovery_reason") == "failed_verification"
        for event in output
    )
    assert any(
        event.event_type == "lease_granted" and event.payload["node_id"] == "check-final"
        for event in output
    )


def test_passed_verification_recovers_final_check_and_retires_failure_branch() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-implementation",
                "kind": "worker",
                "role": "builder",
                "state": "completed",
                "task_region_id": "implementation-region",
                "candidate_id": "candidate-1",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-implementation",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": "candidate-1",
                "task_region_id": "implementation-region",
                "value": {"summary": "candidate under test"},
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-implementation",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "implementation-region",
                "candidate_id": "candidate-1",
            },
            3,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-implementation-passed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-implementation",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-1",
                "task_region_id": "implementation-region",
                "outcome": "passed",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "R-1", "grade": "A"}],
                },
            },
            4,
        ),
        _event(
            "verification_passed",
            {
                "node_id": "verifier-implementation",
                "verifier_node_id": "verifier-implementation",
                "candidate_id": "candidate-1",
                "outcome": "passed",
                "record_id": "verification-implementation-passed",
                "task_region_id": "implementation-region",
            },
            5,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-gap",
                "kind": "planner",
                "role": "gap_planner",
                "state": "planned",
                "task_region_id": "gap-region",
            },
            6,
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-corrective",
                "kind": "worker",
                "role": "fixer",
                "state": "planned",
                "task_region_id": "corrective-region",
                "candidate_id": "candidate-fix",
            },
            7,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-corrective",
                "kind": "verifier",
                "role": "verifier",
                "state": "planned",
                "task_region_id": "corrective-region",
                "candidate_id": "candidate-fix",
            },
            8,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "planned",
                "task_region_id": "final-region",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            9,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-verifier-gap",
                "from_node_id": "verifier-implementation",
                "from_port": "verification_report",
                "to_node_id": "planner-gap",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "failed",
                },
            },
            10,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-gap-corrective",
                "from_node_id": "planner-gap",
                "from_port": "classified_gap",
                "to_node_id": "worker-corrective",
                "to_port": "classified_gap",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "gap_classification",
                    "schema": "GapClassification",
                    "classification": "corrective_work_required",
                },
            },
            11,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-corrective-verifier",
                "from_node_id": "worker-corrective",
                "from_port": "candidate",
                "to_node_id": "verifier-corrective",
                "to_port": "candidate_under_test",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                },
            },
            12,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-corrective-final",
                "from_node_id": "verifier-corrective",
                "from_port": "verification_report",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            },
            13,
        ),
    ]

    output = _apply(events, "reconcile", {})

    recovery_edge = next(
        event
        for event in output
        if event.event_type == "edge_created"
        and event.payload.get("metadata", {}).get("purpose")
        == "passed_verification_final_invariant_recovery"
    )
    assert recovery_edge.payload["from_node_id"] == "verifier-implementation"
    assert recovery_edge.payload["to_node_id"] == "check-final"
    assert recovery_edge.payload["accepted_record_selector"] == {
        "record_type": "verification_report",
        "schema": "VerificationReport",
        "outcome": "passed",
    }
    assert any(
        event.event_type == "input_bound"
        and event.payload["to_node_id"] == "check-final"
        and event.payload["record_ids"] == ["verification-implementation-passed"]
        for event in output
    )
    retired_node_ids = {
        event.payload["node_id"] for event in output if event.event_type == "node_retired"
    }
    assert retired_node_ids == {"planner-gap", "worker-corrective", "verifier-corrective"}

    next_output = _apply(
        events + output,
        "schedule_tick",
        {"base_snapshot_id": "S0"},
    )

    assert any(
        event.event_type == "lease_granted" and event.payload["node_id"] == "check-final"
        for event in next_output
    )
    task_states = project_task_states([*events, *output])
    assert task_states["gap-region"] == "accepted"
    assert task_states["corrective-region"] == "accepted"


def test_reliable_plan_verification_does_not_synthesize_legacy_final_check() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "verifier-plan",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "plan-region",
                "semantic_stage": "plan_verification",
                "reliable_plan_skeleton_id": "skeleton-1",
                "candidate_id": "plan-candidate",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-plan-passed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-plan",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "plan-candidate",
                "task_region_id": "plan-region",
                "outcome": "passed",
                "value": {"outcome": "passed"},
            },
            2,
        ),
        _event(
            "verification_passed",
            {
                "node_id": "verifier-plan",
                "verifier_node_id": "verifier-plan",
                "candidate_id": "plan-candidate",
                "outcome": "passed",
                "record_id": "verification-plan-passed",
                "task_region_id": "plan-region",
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-gap-plan",
                "kind": "planner",
                "role": "gap_planner",
                "state": "planned",
                "task_region_id": "plan-recovery-region",
                "reliable_plan_skeleton_id": "skeleton-1",
            },
            4,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-verifier-plan-gap",
                "from_node_id": "verifier-plan",
                "from_port": "verification_report",
                "to_node_id": "planner-gap-plan",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "failed",
                },
            },
            5,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert any(
        event.event_type == "node_retired" and event.payload["node_id"] == "planner-gap-plan"
        for event in output
    )
    assert not any(
        event.event_type == "node_created"
        and event.payload.get("command_binding") == "dynamic_feature_hidden_oracle"
        for event in output
    )


def test_passed_verification_final_check_sweep_skips_cycle_forming_edge() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "verifier-implementation",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "implementation-region",
                "candidate_id": "candidate-1",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-implementation-passed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-implementation",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-1",
                "task_region_id": "implementation-region",
                "outcome": "passed",
                "value": {
                    "outcome": "passed",
                    "grades": [{"requirement_id": "R-1", "grade": "A"}],
                },
            },
            2,
        ),
        _event(
            "verification_passed",
            {
                "node_id": "verifier-implementation",
                "verifier_node_id": "verifier-implementation",
                "candidate_id": "candidate-1",
                "outcome": "passed",
                "record_id": "verification-implementation-passed",
                "task_region_id": "implementation-region",
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-gap",
                "kind": "planner",
                "role": "gap_planner",
                "state": "planned",
                "task_region_id": "gap-region",
            },
            4,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-verifier-gap",
                "from_node_id": "verifier-implementation",
                "from_port": "verification_report",
                "to_node_id": "planner-gap",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "failed",
                },
            },
            5,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "planned",
                "task_region_id": "final-region",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            6,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-check-back-to-verifier",
                "from_node_id": "check-final",
                "from_port": "check_result",
                "to_node_id": "verifier-implementation",
                "to_port": "verification_evidence",
                "required": False,
                "accepted_record_selector": {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                },
            },
            7,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert not any(
        event.event_type == "edge_created"
        and event.payload.get("from_node_id") == "verifier-implementation"
        and event.payload.get("to_node_id") == "check-final"
        for event in output
    )
    assert any(
        event.event_type == "node_retired" and event.payload["node_id"] == "planner-gap"
        for event in output
    )

    valid_output = _apply(
        events[:-1],
        "reconcile",
        {},
    )
    assert any(
        event.event_type == "edge_created"
        and event.payload.get("metadata", {}).get("purpose")
        == "passed_verification_final_invariant_recovery"
        for event in valid_output
    )
    valid_projection = _project([*events[:-1], *valid_output])
    assert any(
        edge.from_node_id == "verifier-implementation" and edge.to_node_id == "check-final"
        for edge in iter_edges(valid_projection)
    )


def test_corrective_passed_verification_repoints_stranded_final_check() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "verifier-primary",
                "kind": "verifier",
                "role": "verifier",
                "state": "failed",
                "task_region_id": "primary-region",
                "candidate_id": "candidate-primary",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-primary-failed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-primary",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-primary",
                "task_region_id": "primary-region",
                "outcome": "failed",
                "value": {"outcome": "failed"},
            },
            2,
        ),
        _event(
            "verification_failed",
            {
                "node_id": "verifier-primary",
                "verifier_node_id": "verifier-primary",
                "candidate_id": "candidate-primary",
                "outcome": "failed",
                "record_id": "verification-primary-failed",
                "task_region_id": "primary-region",
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "planned",
                "task_region_id": "final-region",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            4,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-primary-pass-final",
                "from_node_id": "verifier-primary",
                "from_port": "verification_report",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "passed",
                },
            },
            5,
        ),
        _event(
            "node_deferred",
            {"node_id": "check-final", "reason": "missing_required_input:verification_evidence"},
            6,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-corrective",
                "kind": "verifier",
                "role": "verifier",
                "state": "completed",
                "task_region_id": "corrective-region",
                "candidate_id": "candidate-corrective",
            },
            7,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "verification-corrective-passed",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-corrective",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": "candidate-corrective",
                "task_region_id": "corrective-region",
                "outcome": "passed",
                "value": {"outcome": "passed"},
            },
            8,
        ),
        _event(
            "verification_passed",
            {
                "node_id": "verifier-corrective",
                "verifier_node_id": "verifier-corrective",
                "candidate_id": "candidate-corrective",
                "outcome": "passed",
                "record_id": "verification-corrective-passed",
                "task_region_id": "corrective-region",
            },
            9,
        ),
    ]

    output = _apply(events, "reconcile", {})

    recovery_edges = [
        event
        for event in output
        if event.event_type == "edge_created"
        and event.payload.get("metadata", {}).get("purpose")
        == "passed_verification_final_invariant_recovery"
    ]
    assert len(recovery_edges) == 1
    assert recovery_edges[0].payload["from_node_id"] == "verifier-corrective"
    assert recovery_edges[0].payload["to_node_id"] == "check-final"
    assert any(
        event.event_type == "input_bound"
        and event.payload["to_node_id"] == "check-final"
        and event.payload["record_ids"] == ["verification-corrective-passed"]
        for event in output
    )


def test_passed_final_check_retires_failure_continuation() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "check-final",
                "kind": "check",
                "role": "invariant_gate",
                "state": "completed",
                "task_region_id": "final-region",
                "command_definition": {"id": "hidden-oracle", "cmd": "true", "must": True},
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "check-result-passed",
                "record_kind": "output",
                "record_type": "check_result",
                "producer_node_id": "check-final",
                "port": "check_result",
                "schema": "CheckResult",
                "task_region_id": "final-region",
                "value": {"status": "passed"},
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "planner-gap-final",
                "kind": "planner",
                "role": "gap_planner",
                "state": "planned",
                "task_region_id": "final-gap-region",
            },
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-final-check-gap",
                "from_node_id": "check-final",
                "from_port": "check_result",
                "to_node_id": "planner-gap-final",
                "to_port": "verification_evidence",
                "required": False,
                "accepted_record_selector": {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                },
            },
            4,
        ),
    ]

    output = _apply(events, "reconcile", {})

    assert [event.payload["node_id"] for event in output if event.event_type == "node_retired"] == [
        "planner-gap-final"
    ]
    task_states = project_task_states([*events, *output])
    assert task_states["final-gap-region"] == "accepted"


def test_schedule_tick_marks_planned_node_ready_when_required_input_bound() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "producer-1", "kind": "worker", "state": "completed"}, 1
        ),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "planned"}, 2),
        _event(
            "edge_created",
            {
                "edge_id": "edge-1",
                "from_node_id": "producer-1",
                "from_port": "candidate",
                "to_node_id": "worker-1",
                "to_port": "candidate",
                "required": True,
            },
            3,
        ),
        _event(
            "input_bound",
            {"edge_id": "edge-1", "to_node_id": "worker-1", "to_port": "candidate"},
            4,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [event.event_type for event in output] == [
        "node_ready",
        "node_state_changed",
        "lease_granted",
        "node_state_changed",
    ]
    assert output[0].payload["node_id"] == "worker-1"
    assert output[1].payload == {
        "node_id": "worker-1",
        "new_state": "ready",
        "trigger": "readiness_evaluator",
    }


def test_output_record_binds_to_producer_class_edge() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "verifier-1", "kind": "verifier", "role": "verifier", "state": "running"},
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
        _event("node_created", {"node_id": "check-final", "kind": "check", "state": "planned"}, 3),
        _event(
            "input_bound",
            {
                "edge_id": "edge-candidate-verifier",
                "to_node_id": "verifier-1",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            4,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-verifier-class-final",
                "from_node_id": "*",
                "from_node_kind": "verifier",
                "from_node_role": "verifier",
                "from_port": "verification_report",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                    "outcome": "passed",
                },
            },
            5,
        ),
    ]

    events = _with_routine_requirement(events, "R1")
    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-1",
            execution_id="exec-1",
            lease_id="lease-1",
            payload={
                "payload_hash": "hash-verification",
                "output_records": [
                    {
                        "record_id": "verification-1",
                        "record_kind": "verification",
                        "record_type": "verification_report",
                        "producer_node_id": "verifier-1",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [{"requirement_id": "R1", "grade": "pass"}],
                        },
                    }
                ],
            },
        ),
    )

    assert any(
        event.event_type == "input_bound"
        and event.payload["edge_id"] == "edge-verifier-class-final"
        and event.payload["to_node_id"] == "check-final"
        and event.payload["to_port"] == "verification_evidence"
        and event.payload["record_ids"] == ["verification-1"]
        for event in output
    )


def test_output_record_does_not_bind_to_non_matching_producer_class_edge() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "role": "builder", "state": "running"},
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
                "base_snapshot_id": "S0",
            },
            2,
        ),
        _event("node_created", {"node_id": "check-final", "kind": "check", "state": "planned"}, 3),
        _event(
            "edge_created",
            {
                "edge_id": "edge-verifier-class-final",
                "from_node_id": "*",
                "from_node_kind": "verifier",
                "from_node_role": "verifier",
                "from_port": "candidate",
                "to_node_id": "check-final",
                "to_port": "candidate_under_test",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "candidate",
                    "schema": "ImplementationCandidate",
                },
            },
            4,
        ),
    ]

    output = _apply(events, "submit_callback", _callback_payload())

    assert not any(
        event.event_type == "input_bound"
        and event.payload["edge_id"] == "edge-verifier-class-final"
        for event in output
    )


def test_schedule_tick_defers_missing_required_input() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "producer-1", "kind": "worker", "state": "completed"}, 1
        ),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "blocked"}, 2),
        _event(
            "edge_created",
            {
                "edge_id": "edge-1",
                "from_node_id": "producer-1",
                "from_port": "candidate",
                "to_node_id": "worker-1",
                "to_port": "candidate",
                "required": True,
            },
            3,
        ),
        _event(
            "lease_granted",
            {
                "lease_id": "lease-authority-1",
                "node_id": "authority-1",
                "generation": 1,
            },
            4,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [(event.event_type, event.payload) for event in output] == [
        ("node_deferred", {"node_id": "worker-1", "reason": "missing_required_input:candidate"})
    ]


def test_schedule_tick_emits_dead_input_for_terminal_failed_source() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "producer-1", "kind": "worker", "state": "failed"}, 1),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "blocked"}, 2),
        _event(
            "edge_created",
            {
                "edge_id": "edge-1",
                "from_node_id": "producer-1",
                "from_port": "candidate",
                "to_node_id": "worker-1",
                "to_port": "candidate",
                "required": True,
            },
            3,
        ),
        _event(
            "input_bound",
            {"edge_id": "edge-1", "to_node_id": "worker-1", "to_port": "candidate"},
            4,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [(event.event_type, event.payload) for event in output] == [
        (
            "dead_input_detected",
            {
                "node_id": "worker-1",
                "from_node_id": "producer-1",
                "to_port": "candidate",
                "reason": "upstream_failed:producer-1",
            },
        ),
        ("node_deferred", {"node_id": "worker-1", "reason": "upstream_failed:producer-1"}),
    ]


def test_schedule_tick_dedupes_unchanged_missing_required_input() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "producer-1", "kind": "worker", "state": "completed"}, 1
        ),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "blocked"}, 2),
        _event(
            "edge_created",
            {
                "edge_id": "edge-1",
                "from_node_id": "producer-1",
                "from_port": "candidate",
                "to_node_id": "worker-1",
                "to_port": "candidate",
                "required": True,
            },
            3,
        ),
    ]

    first = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})
    second = _apply(
        [*events, *first],
        "schedule_tick",
        {"base_snapshot_id": "S0"},
    )

    assert [(event.event_type, event.payload) for event in first] == [
        ("node_deferred", {"node_id": "worker-1", "reason": "missing_required_input:candidate"})
    ]
    assert second == []


def test_schedule_tick_defers_unapproved_gate_input() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "gate-1", "kind": "gate", "state": "completed"}, 1),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "blocked"}, 2),
        _event(
            "edge_created",
            {
                "edge_id": "edge-gate",
                "from_node_id": "gate-1",
                "from_port": "decision",
                "to_node_id": "worker-1",
                "to_port": "approval",
                "required": True,
            },
            3,
        ),
        _event(
            "input_bound",
            {"edge_id": "edge-gate", "to_node_id": "worker-1", "to_port": "approval"},
            4,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [(event.event_type, event.payload) for event in output] == [
        ("node_deferred", {"node_id": "worker-1", "reason": "gate_not_approved:gate-1"})
    ]


def test_schedule_tick_allows_approved_gate_input() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "gate-1", "kind": "gate", "state": "completed"}, 1),
        _event("approval_decision_recorded", {"node_id": "gate-1", "decision": "approved"}, 2),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "blocked"}, 3),
        _event(
            "edge_created",
            {
                "edge_id": "edge-gate",
                "from_node_id": "gate-1",
                "from_port": "decision",
                "to_node_id": "worker-1",
                "to_port": "approval",
                "required": True,
            },
            4,
        ),
        _event(
            "input_bound",
            {"edge_id": "edge-gate", "to_node_id": "worker-1", "to_port": "approval"},
            5,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [event.event_type for event in output] == [
        "node_ready",
        "node_state_changed",
        "lease_granted",
        "node_state_changed",
    ]


def test_schedule_tick_defers_ungranted_authority_request_input() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "authority-1", "kind": "authority_request", "state": "completed"},
            1,
        ),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "blocked"}, 2),
        _event(
            "edge_created",
            {
                "edge_id": "edge-authority",
                "from_node_id": "authority-1",
                "from_port": "authority_decision",
                "to_node_id": "worker-1",
                "to_port": "authority",
                "required": True,
            },
            3,
        ),
        _event(
            "input_bound",
            {"edge_id": "edge-authority", "to_node_id": "worker-1", "to_port": "authority"},
            4,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [(event.event_type, event.payload) for event in output] == [
        (
            "node_deferred",
            {"node_id": "worker-1", "reason": "authority_not_granted:authority-1"},
        )
    ]


def test_schedule_tick_allows_granted_authority_request_input() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "authority-1", "kind": "authority_request", "state": "completed"},
            1,
        ),
        _event("authority_decision_recorded", {"node_id": "authority-1", "decision": "granted"}, 2),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "blocked"}, 3),
        _event(
            "edge_created",
            {
                "edge_id": "edge-authority",
                "from_node_id": "authority-1",
                "from_port": "authority_decision",
                "to_node_id": "worker-1",
                "to_port": "authority",
                "required": True,
            },
            4,
        ),
        _event(
            "input_bound",
            {"edge_id": "edge-authority", "to_node_id": "worker-1", "to_port": "authority"},
            5,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [event.event_type for event in output] == [
        "node_ready",
        "node_state_changed",
        "lease_granted",
        "node_state_changed",
    ]


def test_schedule_tick_projection_ready_state_comes_from_node_state_changed() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "planned"}, 1),
    ]

    output = _apply(events, "schedule_tick", {"max_grants": 0})
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "node_ready",
        "node_state_changed",
        "node_deferred",
    ]
    assert output[1].payload["new_state"] == "ready"
    assert output[2].payload["reason"] == "max_grants_reached"
    assert node_state(projection, "worker-1") == "ready"
    assert ready_nodes_view(projection) == ["worker-1"]


def test_schedule_tick_check_precondition_requires_command_definition() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "check-1", "kind": "check", "state": "planned"}, 1),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [(event.event_type, event.payload) for event in output] == [
        (
            "node_deferred",
            {"node_id": "check-1", "reason": "precondition_failed:has_command_definition"},
        )
    ]


def test_schedule_tick_rechecks_ready_check_precondition_requires_command_definition() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "check-1", "kind": "check", "state": "ready"}, 1),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [(event.event_type, event.payload) for event in output] == [
        (
            "node_deferred",
            {"node_id": "check-1", "reason": "precondition_failed:has_command_definition"},
        )
    ]


def test_schedule_tick_check_precondition_passes_with_command_definition() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "check-1",
                "kind": "check",
                "state": "planned",
                "command_definition": {"argv": ["uv", "run", "pytest"]},
            },
            1,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [event.event_type for event in output] == [
        "node_ready",
        "node_state_changed",
        "lease_granted",
        "node_state_changed",
    ]


def test_schedule_tick_check_precondition_passes_with_resolved_known_command_binding() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "check-1",
                "kind": "check",
                "role": "check",
                "state": "planned",
                "command_binding": "dynamic_feature_hidden_oracle",
                "command_definition": {
                    "id": "check-1",
                    "cmd": "true",
                    "must": True,
                    "source": "dynamic_feature_hidden_oracle_binding",
                },
            },
            1,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [event.event_type for event in output] == [
        "node_ready",
        "node_state_changed",
        "lease_granted",
        "node_state_changed",
    ]


def test_schedule_tick_external_claim_missing_key_is_invalid() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "external-1",
                "kind": "worker",
                "state": "planned",
                "resource_claims": [{"mode": "external", "scope": "external"}],
            },
            1,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [(event.event_type, event.payload) for event in output] == [
        ("node_deferred", {"node_id": "external-1", "reason": "invalid_claim:external_missing_key"})
    ]


def test_acknowledge_start_validates_lease_identity_and_marks_running() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "planner-1", "kind": "planner", "state": "leased"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "planner-1",
                "lease_id": "lease-planner-1",
                "generation": 1,
                "execution_id": "exec-planner-1",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "acknowledge_start",
        {
            "node_id": "planner-1",
            "lease_id": "lease-planner-1",
            "lease_generation": 1,
            "execution_id": "exec-planner-1",
        },
    )

    assert [(event.event_type, event.payload) for event in output] == [
        (
            "node_state_changed",
            {
                "node_id": "planner-1",
                "new_state": "running",
                "trigger": "runtime_start_acknowledged",
            },
        )
    ]


def test_acknowledge_start_rejects_wrong_execution_id() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "planner-1", "kind": "planner", "state": "leased"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "planner-1",
                "lease_id": "lease-planner-1",
                "generation": 1,
                "execution_id": "exec-planner-1",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "acknowledge_start",
        {
            "node_id": "planner-1",
            "lease_id": "lease-planner-1",
            "lease_generation": 1,
            "execution_id": "exec-other",
        },
    )

    assert output[0].event_type == "command_rejected"
    assert output[0].payload["reason"] == "execution_incompatible"


def test_agent_died_revokes_active_lease_and_requires_differentiating_recovery() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[0].payload == {
        "lease_id": "lease-1",
        "node_id": "worker-1",
        "generation": 1,
        "execution_id": "exec-1",
        "reason": "process_exit",
    }
    assert output[2].payload["record_type"] == "failure_record"
    assert output[2].payload["value"] == {
        "failed_node_id": "worker-1",
        "phase": "runtime",
        "failure_class": "infrastructure_failure",
        "error_class": "runtime_death_recovery_required",
        "retryable": True,
        "lease_id": "lease-1",
        "execution_id": "exec-1",
        "lease_generation": 1,
        "reason": "process_exit",
        "attempt_number": 1,
        "max_attempts": 3,
    }
    assert leases_view(projection)["lease-1"].state == "revoked"
    assert node_state(projection, "worker-1") == "blocked"
    assert output[3].payload == {
        "record_id": "recovery-plan-worker-1-lease-1",
        "record_kind": "output",
        "record_type": "recovery_plan",
        "producer_node_id": "worker-1",
        "port": "recovery_plan",
        "schema": "RecoveryPlan",
        "value": {
            "action": "pause",
            "responsible_actor": "controller",
            "graph_changes": [{"op": "set_node_state", "node_id": "worker-1", "state": "blocked"}],
            "reason": "process_exit",
            "failure_class": "infrastructure_failure",
            "retry_basis": "no_differentiating_action",
            "attempt_number": 1,
            "max_attempts": 3,
        },
    }
    assert "retry_base_snapshot_id" not in output[3].payload["value"]
    assert output[4].payload == {
        "node_id": "worker-1",
        "new_state": "blocked",
        "trigger": "agent_died_recovery_required",
        "reason": "missing_health_evidence_or_changed_recovery_action",
        "attempt_number": 1,
    }


def test_agent_died_invalid_execution_contract_is_terminal_invalid_plan_failure() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "submission quality gate contract is invalid: worker effect_contract is missing",
            "failure_class": "invalid_plan_failure",
            "error_class": "invalid_execution_contract",
        },
    )

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[2].payload["value"] == {
        "failed_node_id": "worker-1",
        "phase": "dispatch",
        "failure_class": "invalid_plan_failure",
        "error_class": "invalid_execution_contract",
        "retryable": False,
        "lease_id": "lease-1",
        "execution_id": "exec-1",
        "lease_generation": 1,
        "reason": "submission quality gate contract is invalid: worker effect_contract is missing",
    }
    assert output[3].payload["new_state"] == "failed"
    assert not any(
        event.event_type in {"runtime_retry_scheduled", "recovery_plan_created"}
        or event.payload.get("record_type") == "recovery_plan"
        for event in output
    )


def test_agent_died_check_missing_command_fails_without_retry() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "check-1", "kind": "check", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "check-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "check node missing command_definition",
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[2].payload["record_type"] == "failure_record"
    assert output[2].payload["value"] == {
        "failed_node_id": "check-1",
        "phase": "runtime",
        "failure_class": "infrastructure_failure",
        "error_class": "runtime_configuration_error",
        "retryable": False,
        "lease_id": "lease-1",
        "execution_id": "exec-1",
        "lease_generation": 1,
        "reason": "check node missing command_definition",
    }
    assert output[3].payload == {
        "node_id": "check-1",
        "new_state": "failed",
        "trigger": "non_retryable_runtime_error",
        "reason": "check node missing command_definition",
    }
    assert leases_view(projection)["lease-1"].state == "revoked"
    assert node_state(projection, "check-1") == "failed"


@pytest.mark.parametrize("metric", ["entries", "bytes"])
def test_agent_died_cache_scan_budget_failure_is_terminal(metric: str) -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "planner-1", "kind": "planner", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "planner-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]
    reason = (
        f"cache scan {metric} budget exceeded at "
        "'/repo/ui/node_modules/pkg': limit=10000, observed=10001"
    )

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": reason,
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert not any(event.event_type == "runtime_retry_scheduled" for event in output)
    assert output[2].payload["value"]["error_class"] == "runtime_configuration_error"
    assert output[2].payload["value"]["failure_class"] == "infrastructure_failure"
    assert output[2].payload["value"]["retryable"] is False
    assert output[3].payload["new_state"] == "failed"
    assert output[3].payload["trigger"] == "non_retryable_runtime_error"
    assert node_state(projection, "planner-1") == "failed"


def test_agent_died_retry_backoff_blocks_until_not_before() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]
    clock = FakeClock()
    id_gen = SequentialIdGenerator()

    output = apply_command(
        _project(events),
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
            "retry_backoff_seconds": 60,
        },
        _default_context(events, "agent_died"),
        clock,
        id_gen,
    )
    retry_not_before = (clock.now() + timedelta(seconds=60)).isoformat()
    projection = _project([*events, *output])

    assert output[2].event_type == "output_record_accepted"
    assert output[2].payload["record_type"] == "failure_record"
    assert output[3].event_type == "runtime_retry_scheduled"
    assert output[3].payload["retry_after_seconds"] == 60
    assert output[3].payload["retry_not_before"] == retry_not_before
    assert output[4].event_type == "output_record_accepted"
    assert output[4].payload["record_type"] == "recovery_plan"
    assert output[4].payload["value"] == {
        "action": "retry",
        "responsible_actor": "controller",
        "graph_changes": [{"op": "set_node_state", "node_id": "worker-1", "state": "blocked"}],
        "reason": "process_exit",
        "failure_class": "infrastructure_failure",
        "retry_basis": "retry_backoff_only",
        "attempt_number": 2,
        "max_attempts": 3,
        "retry_after_seconds": 60,
        "retry_not_before": retry_not_before,
    }
    assert output[5].payload == {
        "node_id": "worker-1",
        "new_state": "blocked",
        "trigger": "agent_died_retry_backoff_scheduled",
        "retry_not_before": retry_not_before,
        "attempt_number": 2,
    }
    assert node_state(projection, "worker-1") == "blocked"

    immediate = apply_command(
        projection,
        [*events, *output],
        "schedule_tick",
        {"base_snapshot_id": "S0"},
        _default_context([*events, *output], "schedule_tick"),
        clock,
        id_gen,
    )
    assert [(event.event_type, event.payload) for event in immediate] == [
        (
            "node_deferred",
            {
                "node_id": "worker-1",
                "reason": f"retry_backoff_until:{retry_not_before}",
            },
        )
    ]

    clock.advance(61)
    later = apply_command(
        _project([*events, *output, *immediate]),
        [*events, *output, *immediate],
        "schedule_tick",
        {"base_snapshot_id": "S0"},
        _default_context([*events, *output, *immediate], "schedule_tick"),
        clock,
        id_gen,
    )
    assert [event.event_type for event in later] == [
        "node_ready",
        "node_state_changed",
        "lease_granted",
        "node_state_changed",
    ]
    assert later[2].payload["node_id"] == "worker-1"
    assert later[3].payload == {
        "node_id": "worker-1",
        "new_state": "leased",
        "trigger": "scheduler_grants_lease",
    }


def test_agent_died_retry_records_classified_failure_before_scheduling_retry() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
                "base_snapshot_id": "routine-snapshot",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
        },
    )

    event_types = [event.event_type for event in output]
    failure_index = next(
        index
        for index, event in enumerate(output)
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "failure_record"
    )
    assert "runtime_retry_scheduled" not in event_types
    recovery_index = next(
        index
        for index, event in enumerate(output)
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "recovery_plan"
    )

    assert failure_index < recovery_index

    failure_value = output[failure_index].payload["value"]
    assert failure_value["failure_class"] == "infrastructure_failure"
    assert failure_value["retryable"] is True
    assert failure_value["error_class"] == "runtime_death_recovery_required"
    assert failure_value["attempt_number"] == 1

    recovery_value = output[recovery_index].payload["value"]
    assert recovery_value["retry_base_snapshot_id"] == "routine-snapshot"


def test_agent_died_retry_plan_defaults_legacy_missing_budget_to_three() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    unbounded_output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
        },
    )
    unbounded_failure = next(
        event
        for event in unbounded_output
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "failure_record"
    )
    unbounded_recovery = next(
        event
        for event in unbounded_output
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "recovery_plan"
    )
    assert unbounded_failure.payload["value"]["max_attempts"] == 3
    assert unbounded_recovery.payload["value"]["max_attempts"] == 3

    bounded_output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
            "max_attempts": 3,
        },
    )
    bounded_failure = next(
        event
        for event in bounded_output
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "failure_record"
    )
    bounded_recovery = next(
        event
        for event in bounded_output
        if event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "recovery_plan"
    )
    assert bounded_failure.payload["value"]["max_attempts"] == 3
    assert bounded_recovery.payload["value"]["max_attempts"] == 3


def test_agent_died_fails_node_when_max_attempts_exhausted() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "state": "running",
                "attempt_number": 2,
            },
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
            "max_attempts": 2,
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[2].payload["record_type"] == "failure_record"
    assert output[2].payload["value"] == {
        "failed_node_id": "worker-1",
        "phase": "runtime",
        "failure_class": "infrastructure_failure",
        "error_class": "max_attempts_exhausted",
        "retryable": False,
        "lease_id": "lease-1",
        "execution_id": "exec-1",
        "lease_generation": 1,
        "reason": "process_exit",
        "attempt_number": 2,
        "max_attempts": 2,
    }
    assert output[3].payload == {
        "node_id": "worker-1",
        "new_state": "failed",
        "trigger": "max_attempts_exhausted",
        "reason": "process_exit",
        "attempt_number": 2,
        "max_attempts": 2,
    }
    assert leases_view(projection)["lease-1"].state == "revoked"
    assert node_state(projection, "worker-1") == "failed"


@pytest.mark.parametrize("kind", ["oversight", "appeal", "review"])
@pytest.mark.parametrize("declared_max_attempts", [None, 0])
def test_legacy_agent_alias_exhausts_at_effective_default_budget(
    kind: str,
    declared_max_attempts: int | None,
) -> None:
    node_payload: dict[str, object] = {
        "node_id": "oversight-1",
        "kind": kind,
        "role": "oversight",
        "state": "running",
        "attempt_number": 3,
    }
    if declared_max_attempts is not None:
        node_payload["max_attempts"] = declared_max_attempts
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", node_payload, 1),
        _event(
            "lease_granted",
            {
                "node_id": "oversight-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
        },
    )

    assert not any(event.event_type == "runtime_retry_scheduled" for event in output)
    terminal = output[-1]
    assert terminal.event_type == "node_state_changed"
    assert terminal.payload["new_state"] == "failed"
    assert terminal.payload["trigger"] == "max_attempts_exhausted"
    assert terminal.payload["max_attempts"] == 3


def test_agent_died_rate_limit_revokes_lease_and_fails_without_retry() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "planner-1", "kind": "planner", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "planner-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]
    reason = "Agent runner 'cli_subprocess' hit rate limit (resets at 14:30)"

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": reason,
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[2].payload["record_type"] == "failure_record"
    assert output[2].payload["value"] == {
        "failed_node_id": "planner-1",
        "phase": "runtime",
        "failure_class": "infrastructure_failure",
        "error_class": "agent_rate_limited",
        "retryable": False,
        "lease_id": "lease-1",
        "execution_id": "exec-1",
        "lease_generation": 1,
        "reason": reason,
    }
    assert output[3].payload == {
        "node_id": "planner-1",
        "new_state": "failed",
        "trigger": "agent_rate_limited",
        "reason": reason,
    }
    assert leases_view(projection)["lease-1"].state == "revoked"
    assert node_state(projection, "planner-1") == "failed"


def test_agent_died_retry_budget_is_durable_across_calls_and_checkpoint_replay() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "oversight-1",
                "kind": "oversight",
                "role": "oversight",
                "state": "running",
                "attempt_number": 1,
                "max_attempts": 3,
            },
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "oversight-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    for attempt in (1, 2):
        retry = _apply(
            events,
            "agent_died",
            {
                "lease_id": f"lease-{attempt}",
                "execution_id": f"exec-{attempt}",
                "reason": "callback_contract_conflict",
                "retry_backoff_seconds": 1,
                "max_attempts": 3,
            },
        )
        assert any(event.event_type == "runtime_retry_scheduled" for event in retry)
        events.extend(retry)
        position = max(event.position for event in events) + 1
        events.extend(
            [
                _event(
                    "node_state_changed",
                    {
                        "node_id": "oversight-1",
                        "new_state": "ready",
                        "trigger": "retry_backoff_elapsed",
                        "attempt_number": attempt + 1,
                    },
                    position,
                ),
                _event(
                    "lease_granted",
                    {
                        "node_id": "oversight-1",
                        "lease_id": f"lease-{attempt + 1}",
                        "generation": attempt + 1,
                        "execution_id": f"exec-{attempt + 1}",
                    },
                    position + 1,
                ),
            ]
        )

    exhausted = _apply_from_checkpoint(
        events,
        "agent_died",
        {
            "lease_id": "lease-3",
            "execution_id": "exec-3",
            "reason": "callback_contract_conflict",
            "retry_backoff_seconds": 1,
            "max_attempts": 3,
        },
    )
    events.extend(exhausted)
    replayed = _project(events)

    assert len([event for event in events if event.event_type == "agent_died"]) == 3
    assert len([event for event in events if event.event_type == "runtime_retry_scheduled"]) == 2
    assert not any(event.event_type == "runtime_retry_scheduled" for event in exhausted)
    assert any(
        event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "failure_record"
        and event.payload.get("value", {}).get("error_class") == "max_attempts_exhausted"
        for event in exhausted
    )
    assert node_state(replayed, "oversight-1") == "failed"
    assert all(lease.state != "active" for lease in leases_view(replayed).values())


def test_agent_died_usage_limit_revokes_lease_and_fails_without_retry() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created", {"node_id": "verifier-1", "kind": "verifier", "state": "running"}, 1
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]
    reason = (
        "Agent runner 'codex_server' execution failed: Codex session ended with status: "
        "failed - You've hit your usage limit for GPT-5.3-Codex-Spark. "
        "Switch to another model now, or try again at 5:25 PM."
    )

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": reason,
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[2].payload["value"]["error_class"] == "agent_rate_limited"
    assert output[2].payload["value"]["failure_class"] == "infrastructure_failure"
    assert output[2].payload["value"]["retryable"] is False
    assert output[3].payload["trigger"] == "agent_rate_limited"
    assert leases_view(projection)["lease-1"].state == "revoked"
    assert node_state(projection, "verifier-1") == "failed"


def test_agent_died_completes_non_gap_planner_after_accepted_patch() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "planner-1", "kind": "planner", "role": "planner", "state": "running"},
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "planner-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-1",
                "proposed_by_node_id": "planner-1",
                "successor_planner_node_ids": ["planner-gap"],
            },
            3,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "node_state_changed",
    ]
    assert output[2].payload == {
        "node_id": "planner-1",
        "new_state": "completed",
        "trigger": "accepted_graph_patch_before_agent_death",
    }
    assert node_state(projection, "planner-1") == "completed"


def test_agent_died_requeues_gap_planner_after_accepted_patch() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "planner-gap",
                "kind": "planner",
                "role": "gap_planner",
                "state": "running",
            },
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "planner-gap",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-1",
                "proposed_by_node_id": "planner-gap",
                "successor_planner_node_ids": [],
            },
            3,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
        },
    )

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[2].payload["record_type"] == "failure_record"
    assert output[3].payload["record_type"] == "recovery_plan"
    assert output[4].payload["new_state"] == "blocked"


def _recovery_exhausted_events() -> list[EventEnvelope]:
    return [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "dynamic-worker-1", "kind": "worker", "state": "running"},
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "dynamic-worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]


def test_agent_died_recovery_exhausted_revokes_lease_and_fails_node() -> None:
    events = _recovery_exhausted_events()

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "runtime_execution_missing_no_callback",
            "recovery_exhausted": True,
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[2].payload["record_type"] == "failure_record"
    assert output[2].payload["value"] == {
        "failed_node_id": "dynamic-worker-1",
        "phase": "runtime",
        "failure_class": "infrastructure_failure",
        "error_class": "recovery_budget_exhausted",
        "retryable": False,
        "lease_id": "lease-1",
        "execution_id": "exec-1",
        "lease_generation": 1,
        "reason": "runtime_execution_missing_no_callback",
        "attempt_number": 1,
        "max_attempts": 3,
    }
    assert output[3].payload == {
        "node_id": "dynamic-worker-1",
        "new_state": "failed",
        "trigger": "recovery_budget_exhausted",
        "reason": "recovery_budget_exhausted",
        "attempt_number": 1,
        "max_attempts": 3,
    }
    assert leases_view(projection)["lease-1"].state == "revoked"
    assert node_state(projection, "dynamic-worker-1") == "failed"


def test_agent_died_recovery_exhausted_schedules_no_retry() -> None:
    events = _recovery_exhausted_events()

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "runtime_execution_missing_no_callback",
            "recovery_exhausted": True,
        },
    )
    projection = _project([*events, *output])

    event_types = [event.event_type for event in output]
    assert "runtime_retry_scheduled" not in event_types
    assert not any(
        event.event_type == "output_record_accepted"
        and event.payload.get("record_type") == "recovery_plan"
        for event in output
    )
    # The direct negation of pre-chunk-3 behaviour: the node used to return to
    # ready (or blocked, with a backoff) so the kernel would requeue it. Now it
    # must be terminally failed instead. Against 7f5c96086, `recovery_exhausted`
    # is not a recognized field on AgentDiedCommand (extra="forbid"), so the
    # whole command is rejected and the node never leaves "running" — this
    # assertion fails there.
    assert node_state(projection, "dynamic-worker-1") == "failed"


def test_agent_died_recovery_exhausted_leaves_no_active_lease() -> None:
    events = _recovery_exhausted_events()

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "runtime_execution_missing_no_callback",
            "recovery_exhausted": True,
        },
    )
    all_events = [*events, *output]
    projection = _project(all_events)
    snapshot = project_graph_projection_snapshot(all_events, projection=projection)

    # The criterion-3 invariant, checked through the real reduction path (not
    # just "a FailureRecord exists"): zero active leases remain for the node.
    assert snapshot.active_leases == {}
    assert node_state(projection, "dynamic-worker-1") == "failed"
    failure_records = [
        record
        for record in projection.records.by_id.values()
        if record.record_type == "failure_record"
    ]
    assert len(failure_records) == 1
    assert failure_records[0].value.error_class == "recovery_budget_exhausted"

    outcome = project_graph_outcome("run-1", snapshot)
    blocked_reason = outcome.blocked_reason
    assert blocked_reason == "graph has failed node(s): dynamic-worker-1: recovery_budget_exhausted"
    assert "active lease(s) without callback" not in blocked_reason


def test_agent_died_max_attempts_takes_precedence_over_recovery_exhausted() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "worker-1",
                "kind": "worker",
                "state": "running",
                "attempt_number": 2,
            },
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
            "max_attempts": 2,
            "recovery_exhausted": True,
        },
    )
    projection = _project([*events, *output])

    assert output[2].payload["value"]["error_class"] == "max_attempts_exhausted"
    assert output[3].payload["trigger"] == "max_attempts_exhausted"
    assert node_state(projection, "worker-1") == "failed"


def test_agent_died_accepted_patch_takes_precedence_over_recovery_exhausted() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "planner-1", "kind": "planner", "role": "planner", "state": "running"},
            1,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "planner-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
        _event(
            "graph_patch_accepted",
            {
                "patch_id": "patch-1",
                "proposed_by_node_id": "planner-1",
                "successor_planner_node_ids": ["planner-gap"],
            },
            3,
        ),
    ]

    output = _apply(
        events,
        "agent_died",
        {
            "lease_id": "lease-1",
            "execution_id": "exec-1",
            "reason": "process_exit",
            "recovery_exhausted": True,
        },
    )
    projection = _project([*events, *output])

    assert [event.event_type for event in output] == [
        "agent_died",
        "lease_revoked",
        "node_state_changed",
    ]
    assert output[2].payload == {
        "node_id": "planner-1",
        "new_state": "completed",
        "trigger": "accepted_graph_patch_before_agent_death",
    }
    assert node_state(projection, "planner-1") == "completed"


def test_agent_died_rejects_unknown_or_inactive_lease() -> None:
    inactive_events = [
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 0),
        _event(
            "lease_granted",
            {"node_id": "worker-1", "lease_id": "lease-1", "generation": 1},
            1,
        ),
        _event("lease_revoked", {"node_id": "worker-1", "lease_id": "lease-1"}, 2),
    ]

    unknown_output = _apply([], "agent_died", {"lease_id": "missing-lease"})
    inactive_output = _apply(
        inactive_events,
        "agent_died",
        {"lease_id": "lease-1"},
    )

    assert unknown_output[0].event_type == "command_rejected"
    assert unknown_output[0].payload["reason"] == "unknown lease"
    assert inactive_output[0].event_type == "command_rejected"
    assert inactive_output[0].payload["reason"] == "lease not active"


def test_agent_died_requires_execution_id_when_lease_records_one() -> None:
    """A lease bound to an execution cannot be revoked without presenting it."""
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "running"}, 1),
        _event(
            "lease_granted",
            {
                "node_id": "worker-1",
                "lease_id": "lease-1",
                "generation": 1,
                "execution_id": "exec-1",
            },
            2,
        ),
    ]

    omitted = _apply(events, "agent_died", {"lease_id": "lease-1"})
    mismatched = _apply(
        events,
        "agent_died",
        {"lease_id": "lease-1", "execution_id": "exec-other"},
    )
    matching = _apply(
        events,
        "agent_died",
        {"lease_id": "lease-1", "execution_id": "exec-1"},
    )

    assert omitted[0].event_type == "command_rejected"
    assert omitted[0].payload["reason"] == "missing execution_id"
    assert mismatched[0].event_type == "command_rejected"
    assert mismatched[0].payload["reason"] == "execution_incompatible"
    assert matching[0].event_type == "agent_died"


def test_schedule_tick_expires_past_leases_only() -> None:
    clock = FakeClock()
    past = (clock.now() - timedelta(seconds=1)).isoformat()
    future = (clock.now() + timedelta(seconds=60)).isoformat()
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "lease_granted",
            {"node_id": "worker-1", "lease_id": "past-lease", "expires_at": past},
            1,
        ),
        _event(
            "lease_granted",
            {"node_id": "worker-2", "lease_id": "future-lease", "expires_at": future},
            2,
        ),
    ]

    output = apply_command(
        _project(events),
        events,
        "schedule_tick",
        {"base_snapshot_id": "S0"},
        _default_context(events, "schedule_tick"),
        clock,
        SequentialIdGenerator(),
    )

    assert [
        event.payload["lease_id"] for event in output if event.event_type == "lease_expired"
    ] == ["past-lease"]


def test_raise_appeal_accepts_well_formed() -> None:
    output = _apply(
        [],
        "raise_appeal",
        {"node_id": "verify-1", "appeal_type": "invalid_test"},
    )

    assert [event.event_type for event in output] == ["appeal_opened", "node_created"]
    assert output[1].payload["kind"] == "oversight"
    assert output[1].payload["role"] == "oversight"
    assert output[1].payload["attempt_number"] == 1
    assert output[1].payload["max_attempts"] == 3
    assert output[1].payload["outputs"] == [
        {
            "port": "recovery_plan",
            "direction": "output",
            "schema": "RecoveryPlan",
            "required": True,
        }
    ]


def test_raise_appeal_rejects_malformed() -> None:
    output = _apply([], "raise_appeal", {"node_id": "verify-1"})

    assert output[0].event_type == "command_rejected"


def test_record_decision_accepts_approval() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "gate-1",
                "kind": "gate",
                "state": "blocked",
                "task_region_id": "task-1",
            },
            1,
        ),
    ]

    output = _apply(
        events,
        "record_decision",
        {
            "decision_type": "approval",
            "node_id": "gate-1",
            "decision": "approved",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert [event.event_type for event in output] == [
        "approval_decision_recorded",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[0].payload["task_region_id"] == "task-1"
    assert output[1].payload == {
        "record_id": "decision_record-gate-1",
        "record_kind": "output",
        "record_type": "decision_record",
        "producer_node_id": "gate-1",
        "port": "decision_record",
        "schema": "DecisionRecord",
        "value": {
            "decision": "approved",
            "decision_type": "approval",
            "decider": {"kind": "human", "id": "alice"},
        },
    }
    assert output[2].payload["new_state"] == "completed"


@pytest.mark.parametrize(
    ("decision_type", "node_kind", "verdict", "expected_state", "has_output"),
    [
        ("approval", "human_gate", "approved", "completed", True),
        ("approval", "human_gate", "rejected", "failed", False),
        ("approval", "human_gate", "deferred", None, False),
        ("authority", "authority_request", "granted", "completed", True),
        ("authority", "authority_request", "denied", "completed", True),
        ("authority", "authority_request", "deferred", None, False),
        ("oversight", "oversight", "accepted", "completed", False),
        ("oversight", "oversight", "rejected", "failed", False),
        ("oversight", "oversight", "invalid_test_accepted", "completed", False),
    ],
)
def test_record_decision_verdict_transition_matrix(
    decision_type: str,
    node_kind: str,
    verdict: str,
    expected_state: str | None,
    has_output: bool,
) -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "decision-1", "kind": node_kind, "state": "running"},
            1,
        ),
        _event(
            "lease_granted",
            {"lease_id": "lease-decision-1", "node_id": "decision-1", "generation": 1},
            2,
        ),
    ]

    output = _apply(
        events,
        "record_decision",
        {
            "decision_type": decision_type,
            "node_id": "decision-1",
            "decision": verdict,
            "scope": {"tools": ["graph_write"]} if decision_type == "authority" else None,
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    event_types = [event.event_type for event in output]
    assert event_types[0] == f"{decision_type}_decision_recorded"
    assert ("output_record_accepted" in event_types) is has_output
    transitions = [
        event.payload["new_state"] for event in output if event.event_type == "node_state_changed"
    ]
    assert transitions == ([expected_state] if expected_state is not None else [])
    assert ("lease_released" in event_types) is (expected_state is not None)


def test_record_decision_accepts_authority_request_with_typed_record() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "authority-1",
                "kind": "authority_request",
                "state": "blocked",
            },
            1,
        ),
    ]

    output = _apply(
        events,
        "record_decision",
        {
            "decision_type": "authority",
            "node_id": "authority-1",
            "decision": "granted",
            "scope": {"tools": ["graph_write"]},
            "expires_at": "2026-01-02T00:00:00+00:00",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert [event.event_type for event in output] == [
        "authority_decision_recorded",
        "output_record_accepted",
        "node_state_changed",
    ]
    assert output[0].payload["decision"] == "granted"
    assert output[1].payload == {
        "record_id": "authority_decision-authority-1",
        "record_kind": "output",
        "record_type": "authority_decision",
        "producer_node_id": "authority-1",
        "port": "authority_decision",
        "schema": "AuthorityDecision",
        "value": {
            "decision": "granted",
            "decision_type": "authority",
            "decider": {"kind": "human", "id": "alice"},
            "scope": {"tools": ["graph_write"]},
            "expires_at": "2026-01-02T00:00:00+00:00",
        },
    }
    assert output[2].payload["new_state"] == "completed"


def test_record_decision_binds_authority_decision_to_worker_input() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "authority-1",
                "kind": "authority_request",
                "state": "running",
            },
            1,
        ),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "planned"}, 2),
        _event(
            "lease_granted",
            {
                "lease_id": "lease-authority-1",
                "node_id": "authority-1",
                "generation": 1,
            },
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-authority",
                "from_node_id": "authority-1",
                "from_port": "authority_decision",
                "to_node_id": "worker-1",
                "to_port": "authority",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "authority_decision",
                    "schema": "AuthorityDecision",
                },
            },
            4,
        ),
    ]

    output = _apply(
        events,
        "record_decision",
        {
            "decision_type": "authority",
            "node_id": "authority-1",
            "decision": "granted",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert [event.event_type for event in output] == [
        "authority_decision_recorded",
        "output_record_accepted",
        "input_bound",
        "node_state_changed",
        "lease_released",
    ]
    assert output[2].payload == {
        "edge_id": "edge-authority",
        "to_node_id": "worker-1",
        "to_port": "authority",
        "record_ids": ["authority_decision-authority-1"],
        "bound_at_position": 0,
    }
    assert output[4].payload == {
        "node_id": "authority-1",
        "lease_id": "lease-authority-1",
        "generation": 1,
    }


def test_record_decision_rejects_authority_for_non_authority_target() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {
                "node_id": "gate-1",
                "kind": "gate",
                "state": "blocked",
            },
            1,
        ),
    ]

    output = _apply(
        events,
        "record_decision",
        {
            "decision_type": "authority",
            "node_id": "gate-1",
            "decision": "granted",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload == {
        "command_type": "record_decision",
        "reason": "authority decisions require authority_request target",
    }


def test_record_decision_rejects_approval_for_non_gate_target() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "ready"},
            1,
        ),
    ]

    output = _apply(
        events,
        "record_decision",
        {
            "decision_type": "approval",
            "node_id": "worker-1",
            "decision": "approved",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert output[0].payload == {
        "command_type": "record_decision",
        "reason": "approval decisions require gate or human_gate target",
    }


def test_record_decision_rejects_missing_target() -> None:
    output = _apply([], "record_decision", {"decision_type": "approval"})

    assert output[0].event_type == "command_rejected"
    assert "invalid command payload" in output[0].payload["reason"]
    assert "payload [missing]" in output[0].payload["reason"]


def test_record_decision_rejects_invalid_decision() -> None:
    output = _apply(
        [_event("node_created", {"node_id": "gate-1", "kind": "gate", "state": "blocked"}, 0)],
        "record_decision",
        {
            "decision_type": "approval",
            "node_id": "gate-1",
            "decision": "maybe",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert output[0].event_type == "command_rejected"
    assert "payload [value_error]" in output[0].payload["reason"]


@pytest.mark.parametrize(
    "decision_type,decision",
    [("approval", "defer"), ("authority", "grant"), ("authority", "deny")],
)
def test_record_decision_command_rejects_removed_aliases(decision_type: str, decision: str) -> None:
    with pytest.raises(ValidationError, match="must be one of"):
        RecordDecisionCommand(
            decision_type=decision_type,
            node_id="gate-1" if decision_type == "approval" else "authority-1",
            decision=decision,
            decider={"kind": "human", "id": "alice"},
        )


@pytest.mark.parametrize(
    "field,value",
    [
        ("node_id", ""),
        ("decision", ""),
        ("decision", "a" * 65),
        ("record_id", ""),
        ("decider", {"kind": ""}),
    ],
)
def test_record_decision_command_rejects_invalid_domain_fields(
    field: str,
    value: object,
) -> None:
    payload: dict[str, object] = {
        "decision_type": "approval",
        "node_id": "gate-1",
        "decision": "approved",
        "decider": {"kind": "human", "id": "alice"},
    }
    payload[field] = value
    with pytest.raises(ValidationError):
        RecordDecisionCommand.model_validate(payload)


def test_record_decision_rejects_malformed_typed_authority_record_atomically() -> None:
    output = _apply(
        [
            _event(
                "run_lifecycle_changed",
                {"to_state": "active"},
                0,
            ),
            _event(
                "node_created",
                {"node_id": "authority-1", "kind": "authority_request", "state": "blocked"},
                1,
            ),
        ],
        "record_decision",
        {
            "decision_type": "authority",
            "node_id": "authority-1",
            "decision": "granted",
            "scope": "graph_write",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert [event.event_type for event in output] == ["command_rejected"]
    assert "invalid command payload" in output[0].payload["reason"]
    assert "payload [dict_type]" in output[0].payload["reason"]


def test_record_decision_rejects_missing_decider() -> None:
    output = _apply(
        [_event("node_created", {"node_id": "gate-1", "kind": "gate", "state": "blocked"}, 0)],
        "record_decision",
        {
            "decision_type": "approval",
            "node_id": "gate-1",
            "decision": "approved",
        },
    )

    assert output[0].event_type == "command_rejected"
    assert "invalid command payload" in output[0].payload["reason"]
    assert "payload [missing]" in output[0].payload["reason"]


def test_record_decision_rejects_unknown_target() -> None:
    output = _apply(
        [],
        "record_decision",
        {
            "decision_type": "approval",
            "node_id": "missing-gate",
            "decision": "approved",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert output[0].event_type == "command_rejected"
    assert "unknown target node" in output[0].payload["reason"]


def test_record_decision_rejects_terminal_target() -> None:
    output = _apply(
        [_event("node_created", {"node_id": "gate-1", "kind": "gate", "state": "completed"}, 0)],
        "record_decision",
        {
            "decision_type": "approval",
            "node_id": "gate-1",
            "decision": "approved",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert output[0].event_type == "command_rejected"
    assert "terminal target node" in output[0].payload["reason"]


@pytest.mark.parametrize("run_state", ["cancelled", "failed", "completed"])
def test_record_decision_rejects_terminal_run(run_state: str) -> None:
    output = _apply(
        [
            _event("run_lifecycle_changed", {"to_state": run_state}, 0),
            _event("node_created", {"node_id": "gate-1", "kind": "gate", "state": "blocked"}, 1),
        ],
        "record_decision",
        {
            "decision_type": "approval",
            "node_id": "gate-1",
            "decision": "approved",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert output[0].event_type == "command_rejected"
    assert "terminal run" in output[0].payload["reason"]


def test_submit_patch_accepts_edge_between_revision_attempt_embedded_nodes() -> None:
    output = _apply(
        [],
        "submit_patch",
        {
            "patch_id": "revision-edge",
            "base_graph_position": -1,
            "ops": [
                {
                    "op": "create_revision_attempt",
                    "task_region_id": "task-1",
                    "failed_candidate_id": "cand-1",
                    "worker_node": {
                        "node_id": "worker-revision-2",
                        "kind": "worker",
                        "role": "builder",
                        "state": "planned",
                        "objective": "Produce a corrected candidate.",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "acceptance": ["candidate resolves the failed requirement"],
                    },
                    "verifier_node": {
                        "node_id": "verifier-revision-2",
                        "kind": "verifier",
                        "role": "verifier",
                        "state": "planned",
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": "edge-revision-candidate",
                    "from_node_id": "worker-revision-2",
                    "from_port": "candidate",
                    "to_node_id": "verifier-revision-2",
                    "to_port": "candidate_under_test",
                    "required": True,
                },
            ],
        },
    )

    assert [event.event_type for event in output] == [
        "graph_patch_accepted",
        "revision_created",
        "node_created",
        "node_created",
        "edge_created",
    ]
    assert output[2].payload["kind"] == "worker"
    assert output[3].payload["kind"] == "verifier"
    assert output[4].payload["from_node_id"] == "worker-revision-2"
    assert output[4].payload["to_node_id"] == "verifier-revision-2"


def test_callback_binds_required_input_by_wildcard_producer_class_edge() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event(
            "node_created",
            {"node_id": "worker-1", "kind": "worker", "state": "completed"},
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "candidate-1",
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-1",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "task_region_id": "task-1",
            },
            2,
        ),
        _event(
            "node_created",
            {
                "node_id": "verifier-replacement",
                "kind": "verifier",
                "role": "verifier",
                "state": "running",
            },
            3,
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-candidate-replacement",
                "from_node_id": "worker-1",
                "from_port": "candidate",
                "to_node_id": "verifier-replacement",
                "to_port": "candidate_under_test",
                "required": True,
            },
            4,
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-candidate-replacement",
                "to_node_id": "verifier-replacement",
                "to_port": "candidate_under_test",
                "record_ids": ["candidate-1"],
            },
            5,
        ),
        _event("node_created", {"node_id": "check-final", "kind": "check", "state": "blocked"}, 6),
        _event(
            "edge_created",
            {
                "edge_id": "edge-verification-evidence",
                "from_node_id": "*",
                "from_node_kind": "verifier",
                "from_node_role": "verifier",
                "from_port": "verification_report",
                "to_node_id": "check-final",
                "to_port": "verification_evidence",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "verification_report",
                    "schema": "VerificationReport",
                },
            },
            7,
        ),
        _event(
            "lease_granted",
            {
                "node_id": "verifier-replacement",
                "lease_id": "lease-replacement",
                "generation": 1,
                "execution_id": "exec-replacement",
                "base_snapshot_id": "S0",
            },
            8,
        ),
    ]

    events = _with_routine_requirement(events, "R-01")
    output = _apply(
        events,
        "submit_callback",
        _callback_payload(
            node_id="verifier-replacement",
            execution_id="exec-replacement",
            lease_id="lease-replacement",
            base_snapshot_id="S0",
            payload_hash="hash-replacement",
            idempotency_key="key-replacement",
            payload={
                "payload_hash": "hash-replacement",
                "output_records": [
                    {
                        "record_id": "verification-replacement",
                        "record_kind": "verification",
                        "record_type": "verification_report",
                        "producer_node_id": "verifier-replacement",
                        "port": "verification_report",
                        "schema": "VerificationReport",
                        "candidate_id": "candidate-1",
                        "outcome": "passed",
                        "value": {
                            "outcome": "passed",
                            "grades": [{"requirement_id": "R-01", "grade": "pass"}],
                        },
                    }
                ],
            },
        ),
    )

    assert any(
        event.event_type == "input_bound"
        and event.payload["edge_id"] == "edge-verification-evidence"
        and event.payload["to_node_id"] == "check-final"
        and event.payload["record_ids"] == ["verification-replacement"]
        for event in output
    ), [(event.event_type, event.payload.get("reason")) for event in output]


def test_schedule_tick_marks_dead_required_input_when_required_source_failed_unbound() -> None:
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "producer-1", "kind": "worker", "state": "failed"}, 1),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "blocked"}, 2),
        _event(
            "edge_created",
            {
                "edge_id": "edge-1",
                "from_node_id": "producer-1",
                "from_port": "candidate",
                "to_node_id": "worker-1",
                "to_port": "candidate",
                "required": True,
            },
            3,
        ),
    ]

    output = _apply(events, "schedule_tick", {"base_snapshot_id": "S0"})

    assert [(event.event_type, event.payload) for event in output] == [
        (
            "node_deferred",
            {"node_id": "worker-1", "reason": "dead_required_input:candidate:producer-1"},
        )
    ]


def test_apply_command_does_not_mutate_the_projection_it_is_given() -> None:
    """The kernel must treat its projection argument as read-only.

    Callers hold the projection across the call: ``GraphController`` keeps the
    one it loaded at the expected position while applying a command against it.
    A handler that mutated in place would leave callers holding state that has
    silently drifted ahead of the position it claims to describe, which is the
    kind of aliasing bug that only shows up as a corrupt checkpoint much later.
    """
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}, 0),
        _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "ready"}, 1),
        _event("node_created", {"node_id": "worker-2", "kind": "worker", "state": "ready"}, 2),
    ]
    commands: list[tuple[str, dict[str, Any]]] = [
        ("schedule_tick", {"lease_seconds": 300, "max_grants": 10}),
        ("reconcile", {}),
        ("complete", {}),
        ("pause", {}),
        ("cancel", {}),
        ("unknown_command_type", {}),
    ]

    for command_type, payload in commands:
        projection = _project(events)
        before = projection_to_checkpoint(projection)

        apply_graph_command(
            projection,
            events,
            command_type,
            payload,
            _default_context(events, command_type),
            FakeClock(),
            SequentialIdGenerator(),
        )

        assert projection_to_checkpoint(projection) == before, command_type
