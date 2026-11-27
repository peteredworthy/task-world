"""Unit tests for the run evidence digest presenter."""

from typing import Any

from orchestrator.api import StepSummary, TaskSummary, build_run_evidence_digest_response
from orchestrator.config.enums import RunStatus, TaskStatus
from orchestrator.config.models import RoutineConfig
from orchestrator.graph import Actor, ActorKind, EventEnvelope, FakeClock, project_lease_view
from orchestrator.state import Attempt, ModelTokenUsage
from orchestrator.state.factory import create_run_from_routine


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "evidence-digest-unit",
            "name": "Evidence Digest Unit",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task Alpha",
                            "task_context": "Do not expose this prompt text.",
                            "verifier": {"rubric": [{"id": "req-1", "text": "Pass."}]},
                        },
                        {
                            "id": "task-2",
                            "title": "Task Beta",
                            "verifier": {"rubric": [{"id": "req-2", "text": "Pass."}]},
                        },
                        {
                            "id": "task-3",
                            "title": "Task Gamma",
                            "verifier": {"rubric": [{"id": "req-3", "text": "Pass."}]},
                        },
                    ],
                }
            ],
        }
    )


def _event(event_type: str, payload: dict[str, Any], position: int) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"{event_type}-{position}",
        run_id="run-1",
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=FakeClock().now(),
        payload=payload,
    )


def _run_with_metrics() -> tuple[Any, str, str]:
    run = create_run_from_routine(_routine(), repo_name="repo-1", source_branch="main")
    run.status = RunStatus.PAUSED
    run.pause_reason = "manual_gate"
    run.last_error = "Graph paused for inspection"

    step = run.steps[0]
    step.tasks[0].status = TaskStatus.PENDING_USER_ACTION
    step.tasks[0].pending_action_type = "clarification"
    step.tasks[1].status = TaskStatus.COMPLETED
    step.tasks[2].status = TaskStatus.FAILED

    attempt = Attempt(attempt_num=1)
    attempt.metrics.duration_ms = 1234
    attempt.metrics.num_actions = 7
    attempt.token_usage_by_model = [
        ModelTokenUsage(
            model="gpt-4o",
            gen_ai_usage_input_tokens=10,
            gen_ai_usage_output_tokens=20,
            gen_ai_usage_cache_read_input_tokens=3,
            gen_ai_usage_cache_creation_input_tokens=2,
            cost_usd=0.00005,
        )
    ]
    run.token_usage_by_model = attempt.token_usage_by_model
    run.total_duration_ms = attempt.metrics.duration_ms
    run.total_num_actions = attempt.metrics.num_actions
    run.steps = []

    return run, step.id, step.tasks[0].id


def _graph_events(step_id: str, task_id: str) -> list[EventEnvelope]:
    return [
        _event(
            "node_created",
            {
                "node_id": "node-a",
                "kind": "worker",
                "role": "builder",
                "state": "running",
                "title": "Task Alpha worker",
                "task_id": task_id,
                "task_region_id": f"{step_id}/{task_id}",
            },
            1,
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "output-1",
                "record_kind": "output",
                "record_type": "fan_out_inputs",
                "producer_node_id": "node-a",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "value": {"summary": "output summary"},
            },
            2,
        ),
        _event(
            "file_state_accepted",
            {
                "record_id": "file-1",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "node-a",
                "port": "file_state",
                "schema": "FileStateRecord",
                "snapshot_id": "snapshot-1",
                "tracked": [{"path": "src/app.py", "classification": "source"}],
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "node-b",
                "kind": "worker",
                "role": "builder",
                "state": "planned",
                "title": "Task Beta worker",
                "task_id": f"{task_id}-beta",
            },
            4,
        ),
        _event(
            "node_deferred",
            {"node_id": "node-b", "reason": "resource_conflict:write:write"},
            5,
        ),
        _event(
            "node_created",
            {
                "node_id": "node-c",
                "kind": "gate",
                "role": "approval",
                "state": "planned",
                "title": "Gate node",
            },
            6,
        ),
        _event(
            "node_deferred",
            {"node_id": "node-c", "reason": "gate_not_approved:gate-c"},
            7,
        ),
        _event(
            "node_created",
            {
                "node_id": "node-review",
                "kind": "review",
                "state": "blocked",
                "title": "Review node",
                "reason": "final invariant blocked",
            },
            8,
        ),
    ]


def test_build_run_evidence_digest_response_hides_evidence_and_limits_nodes() -> None:
    run, step_id, task_id = _run_with_metrics()
    events = _graph_events(step_id, task_id)

    digest = build_run_evidence_digest_response(
        run,
        events,
        pending_actions=[{"action_type": "clarification", "task_id": task_id}],
        max_nodes=2,
        include_node_evidence=False,
        graph_steps=[
            StepSummary(
                id="step",
                config_id="step",
                title="Step",
                completed=False,
                tasks=[
                    TaskSummary(
                        id=f"task-{index}",
                        step_id="step",
                        config_id=f"task-{index}",
                        title=status,
                        status=status,
                        current_attempt=0,
                        max_attempts=3,
                    )
                    for index, status in enumerate(("pending", "completed", "failed"))
                ],
            )
        ],
    )

    assert digest.run_id == run.id
    assert digest.status == "paused"
    assert "execution_mode" not in digest.model_dump()
    assert digest.is_graph_backed is True
    assert digest.run_summary.routine_id == "evidence-digest-unit"
    assert digest.run_summary.repo_name == "repo-1"
    assert digest.run_summary.step_count == 1
    assert digest.run_summary.task_count == 3
    assert digest.run_summary.task_status_counts == {
        "pending": 1,
        "completed": 1,
        "failed": 1,
    }
    assert digest.run_summary.pause_reason == "manual_gate"
    assert digest.run_summary.last_error == "Graph paused for inspection"
    assert digest.blockers == [
        "pause_reason:manual_gate",
        "last_error:Graph paused for inspection",
        "scheduler:blocked:node-review:blocked",
        "scheduler:waiting_resources:node-b:resource_conflict:write:write",
        "scheduler:waiting_gates:node-c:gate_not_approved:gate-c",
        "graph_review:node-review: final invariant blocked",
        "pending_action:clarification",
    ]
    assert digest.scheduler.model_dump() == {
        "graph_event_count": 8,
        "ready_count": 0,
        "blocked_count": 1,
        "waiting_resource_count": 1,
        "waiting_gate_count": 1,
        "active_lease_count": 0,
        "suspended_lease_count": 0,
    }
    assert [node.node_id for node in digest.representative_nodes] == ["node-a", "node-b"]
    assert all(node.evidence_summary is None for node in digest.representative_nodes)
    assert digest.representative_nodes[0].blockers == []
    assert digest.representative_nodes[1].blockers == [
        "scheduler:waiting_resources:resource_conflict:write:write"
    ]
    assert digest.metrics.total_tokens_read == 10


def test_evidence_summary_uses_latest_lease_lifecycle_per_identity() -> None:
    run, step_id, task_id = _run_with_metrics()
    created = _graph_events(step_id, task_id)[0]
    lifecycle_cases = (
        ("lease_granted", "active", "active"),
        ("lease_renewed", "active", "active"),
        ("lease_suspended", "suspended", "suspended"),
        ("lease_released", "released", "terminal"),
        ("lease_revoked", "revoked", "terminal"),
        ("lease_expired", "expired", "terminal"),
    )
    for event_type, projected_state, summary_state in lifecycle_cases:
        events = [
            created,
            _event("lease_granted", {"lease_id": "lease-a", "node_id": "node-a"}, 2),
        ]
        if event_type != "lease_granted":
            events.append(_event(event_type, {"lease_id": "lease-a", "node_id": "node-a"}, 3))
        digest = build_run_evidence_digest_response(run, events)
        lease_view = project_lease_view(events)
        assert len(lease_view["active"]) == (1 if projected_state == "active" else 0)
        assert len(lease_view["suspended"]) == (1 if projected_state == "suspended" else 0)
        assert f"lease={summary_state}" in (digest.representative_nodes[0].evidence_summary or "")


def test_partial_evidence_does_not_claim_stale_active_lease() -> None:
    run, step_id, task_id = _run_with_metrics()
    created = _graph_events(step_id, task_id)[0]
    grant = _event("lease_granted", {"lease_id": "lease-a", "node_id": "node-a"}, 2)
    release = _event("lease_released", {"lease_id": "lease-a", "node_id": "node-a"}, 3)
    digest = build_run_evidence_digest_response(
        run,
        [created, grant, release],
        evidence_by_node={"node-a": (created, grant)},
        partial_evidence_node_ids=frozenset({"node-a"}),
    )
    assert project_lease_view([created, grant, release])["active"] == []
    assert "lease=unavailable" in (digest.representative_nodes[0].evidence_summary or "")


def test_evidence_summary_handles_multiple_lease_identities() -> None:
    run, step_id, task_id = _run_with_metrics()
    created = _graph_events(step_id, task_id)[0]
    events = [
        created,
        _event("lease_granted", {"lease_id": "active", "node_id": "node-a"}, 2),
        _event("lease_granted", {"lease_id": "terminal", "node_id": "node-a"}, 3),
        _event("lease_revoked", {"lease_id": "terminal", "node_id": "node-a"}, 4),
        _event("lease_granted", {"lease_id": "suspended", "node_id": "node-a"}, 5),
        _event("lease_suspended", {"lease_id": "suspended", "node_id": "node-a"}, 6),
    ]
    digest = build_run_evidence_digest_response(run, events)
    lease_view = project_lease_view(events)
    assert len(lease_view["active"]) == 1
    assert len(lease_view["suspended"]) == 1
    assert "lease=active" in (digest.representative_nodes[0].evidence_summary or "")


def test_full_event_evidence_proves_node_less_terminal_lease_ownership() -> None:
    run, step_id, task_id = _run_with_metrics()
    node_a = _graph_events(step_id, task_id)[0]
    node_b = _event(
        "node_created",
        {"node_id": "node-b", "kind": "worker", "state": "running"},
        2,
    )
    events = [
        node_a,
        node_b,
        _event("lease_granted", {"lease_id": "lease-a", "node_id": "node-a"}, 3),
        _event("lease_granted", {"lease_id": "lease-b", "node_id": "node-b"}, 4),
        _event("lease_released", {"lease_id": "lease-a"}, 5),
    ]
    digest = build_run_evidence_digest_response(run, events, max_nodes=2)
    summaries = {node.node_id: node.evidence_summary or "" for node in digest.representative_nodes}
    assert "lease=terminal" in summaries["node-a"]
    assert "lease=active" in summaries["node-b"]
    assert digest.metrics.total_tokens_write == 20
    assert digest.metrics.total_tokens_cache == 5
    assert digest.metrics.total_duration_ms == 1234
    assert digest.metrics.total_num_actions == 7
    assert digest.metrics.token_usage_by_model_count == 1
    assert digest.metrics.estimated_cost_usd is not None


def test_build_run_evidence_digest_response_includes_sanitized_evidence() -> None:
    run, step_id, task_id = _run_with_metrics()
    events = _graph_events(step_id, task_id)

    digest = build_run_evidence_digest_response(
        run,
        events,
        pending_actions=[],
        max_nodes=3,
        include_node_evidence=True,
    )

    assert digest.representative_nodes[0].evidence_summary is not None
    assert "Do not expose this prompt text" not in digest.representative_nodes[0].evidence_summary
    assert digest.representative_nodes[0].evidence_summary.startswith("state=running")
    assert digest.representative_nodes[0].title == "Task Alpha worker"
    assert digest.representative_nodes[0].role == "builder"


def test_build_run_evidence_digest_response_handles_legacy_run() -> None:
    run = create_run_from_routine(_routine(), repo_name="repo-legacy", source_branch="main")
    digest = build_run_evidence_digest_response(run, [])

    assert digest.is_graph_backed is False
    assert digest.blockers == []
    assert digest.scheduler.model_dump() == {
        "graph_event_count": 0,
        "ready_count": 0,
        "blocked_count": 0,
        "waiting_resource_count": 0,
        "waiting_gate_count": 0,
        "active_lease_count": 0,
        "suspended_lease_count": 0,
    }
    assert digest.representative_nodes == []


def test_digest_bounds_action_identities_and_discloses_truncation() -> None:
    run, _, _ = _run_with_metrics()
    actions = [
        {"task_id": f"gate-{index}", "step_id": "step", "action_type": "approval"}
        for index in range(101)
    ]
    digest = build_run_evidence_digest_response(run, [], pending_actions=actions)
    assert digest.pending_action_count == 101
    assert digest.pending_actions is not None
    assert len(digest.pending_actions) == 100
    assert digest.pending_actions[0].task_id == "gate-0"
    assert digest.pending_actions_truncated is True
    assert digest.pending_actions_next_offset == 100
    second = build_run_evidence_digest_response(
        run, [], pending_actions=actions, pending_actions_offset=100
    )
    assert second.pending_action_count == 101
    assert second.pending_actions is not None
    assert [action.task_id for action in second.pending_actions] == ["gate-100"]
    assert second.pending_actions_next_offset is None
    assert "pending_action:approval" in second.blockers
    assert digest.blockers.count("pending_action:approval") == 1
    unavailable = build_run_evidence_digest_response(run, [], pending_actions=None)
    assert unavailable.pending_action_count is None
    assert unavailable.pending_actions is None
    empty = build_run_evidence_digest_response(run, [], pending_actions=[])
    assert empty.pending_action_count == 0
    assert empty.pending_actions == []
