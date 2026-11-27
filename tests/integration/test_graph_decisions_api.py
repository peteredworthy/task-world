"""Integration tests for graph human-decision API view."""

from typing import Any
from uuid import uuid4
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.api import advance_graph_archival_maintenance_once
from orchestrator.api.app import create_app
from orchestrator.api.auth import create_token
from orchestrator.config.models import RoutineConfig
from orchestrator.config import AgentRunnerType, RunStatus
from tests.run_metadata_fixtures import persist_run_fixture
from orchestrator.db import GraphProjectionSnapshotModel, RunModel, init_db
from orchestrator.graph import Actor, ActorKind, EventEnvelope, FakeClock
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.state.factory import create_run_from_routine
from orchestrator.workflow import GraphRunDriver, WorkflowService
from tests.unit.graph_test_utils import canonical_event_payload


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "graph-decisions-api-test",
            "name": "Graph Decisions API Test Routine",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Do one thing",
                            "task_context": "Exercise decision projections.",
                            "verifier": {"rubric": [{"id": "req-1", "text": "Correct."}]},
                        }
                    ],
                }
            ],
        }
    )


def _event(event_type: str, payload: dict[str, Any], position: int = -1) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"{event_type}-{uuid4().hex}",
        run_id="placeholder",
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=FakeClock().now(),
        payload=canonical_event_payload(event_type, payload),
    )


async def _save_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    repo_path: Path | None = None,
) -> None:
    run = create_run_from_routine(
        _routine(),
        repo_name=f"graph-decisions-api-repo-{run_id}",
        source_branch="main",
    )
    run.id = run_id
    if repo_path is not None:
        run.repo_name = repo_path.name
        run.worktree_path = str(repo_path)
        run.agent_runner_type = AgentRunnerType.CODEX_SERVER
    async with session_factory() as session:
        await persist_run_fixture(session, run)
        await session.commit()


async def _seed_decision_graph_run(app: Any, run_id: str) -> None:
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    await _save_run(session_factory, run_id)
    events = [
        _event(
            "node_created",
            {
                "node_id": "gate-1",
                "kind": "gate",
                "state": "ready",
                "gate_type": "human_approval",
                "prompt": "Approve verified candidate?",
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "authority-1",
                "kind": "authority_request",
                "state": "ready",
                "prompt": "Grant docs write authority?",
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-docs",
                "kind": "worker",
                "state": "planned",
                "task_region_id": "task-1",
            },
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "authority-request-1",
                "record_kind": "graph_record",
                "record_type": "authority_request_record",
                "producer_node_id": "authority-1",
                "port": "authority_request_record",
                "schema": "AuthorityRequest",
                "value": {
                    "requested_authority": ["repo:docs/**:write"],
                    "target_node_id": "worker-docs",
                    "target_region_id": "task-1",
                    "reason": "Worker needs docs write access.",
                    "expires_at": "2026-06-13T12:05:00+00:00",
                },
            },
        ),
        _event(
            "node_created",
            {"node_id": "appeal-1", "kind": "appeal", "state": "completed"},
        ),
        _event(
            "node_created",
            {"node_id": "oversight-1", "kind": "oversight", "state": "completed"},
        ),
        _event(
            "oversight_decision_recorded",
            {"appeal_node_id": "appeal-1", "node_id": "oversight-1", "decision": "rejected"},
        ),
        _event(
            "node_created",
            {
                "node_id": "review-1",
                "kind": "review",
                "state": "blocked",
                "blocker": "merge_conflicts",
            },
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()


async def _seed_active_authority_graph_run(
    app: Any, run_id: str, *, repo_path: Path | None = None
) -> None:
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    await _save_run(session_factory, run_id, repo_path=repo_path)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event(
            "node_created",
            {
                "node_id": "authority-1",
                "kind": "authority_request",
                "state": "running",
            },
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "authority-request-1",
                "record_kind": "graph_record",
                "record_type": "authority_request_record",
                "producer_node_id": "authority-1",
                "port": "authority_request_record",
                "schema": "AuthorityRequest",
                "value": {
                    "requested_authority": ["repo:docs/**:write"],
                    "target_node_id": "worker-docs",
                    "reason": "Worker needs docs write access.",
                },
            },
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-1",
                "from_node_id": "authority-1",
                "from_port": "authority_request_record",
                "to_node_id": "authority-1",
                "to_port": "authority_request_record",
            },
        ),
        _event(
            "input_bound",
            {
                "edge_id": "edge-1",
                "to_node_id": "authority-1",
                "to_port": "authority_request_record",
                "record_ids": ["authority-request-1"],
            },
        ),
        _event(
            "lease_granted",
            {
                "lease_id": "lease-authority-1",
                "node_id": "authority-1",
                "generation": 1,
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-docs",
                "kind": "worker",
                "role": "builder",
                "state": "planned",
            },
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-authority-worker",
                "from_node_id": "authority-1",
                "from_port": "authority_decision",
                "to_node_id": "worker-docs",
                "to_port": "authority",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "authority_decision",
                    "schema": "AuthorityDecision",
                },
            },
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()


async def _seed_active_human_gate_graph_run(app: Any, run_id: str) -> None:
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    await _save_run(session_factory, run_id)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event(
            "node_created",
            {
                "node_id": "human-gate-1",
                "kind": "human_gate",
                "state": "running",
                "gate_type": "human_approval",
                "prompt": "Approve reviewed output?",
            },
        ),
        _event(
            "output_record_accepted",
            {
                "record_id": "decision-request-1",
                "record_kind": "graph_record",
                "record_type": "decision_request",
                "producer_node_id": "human-gate-1",
                "port": "decision_request",
                "schema": "DecisionRequest",
                "value": {
                    "decision_type": "approval",
                    "options": ["approved", "rejected"],
                    "default_option": "rejected",
                    "consequence_summary": "Release the successor when approved.",
                },
            },
        ),
        _event(
            "lease_granted",
            {
                "lease_id": "lease-human-gate-1",
                "node_id": "human-gate-1",
                "generation": 1,
            },
        ),
        _event(
            "node_created",
            {
                "node_id": "worker-successor",
                "kind": "worker",
                "role": "builder",
                "state": "planned",
            },
        ),
        _event(
            "edge_created",
            {
                "edge_id": "edge-gate-successor",
                "from_node_id": "human-gate-1",
                "from_port": "decision_record",
                "to_node_id": "worker-successor",
                "to_port": "approval",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "decision_record",
                    "schema": "DecisionRecord",
                },
            },
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()


async def test_decisions_endpoint_reflects_seeded_gates_and_appeals(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_decision_graph_run(app, run_id)

    response = await client.get(f"/api/runs/{run_id}/graph/decisions")

    assert response.status_code == 200
    body = response.json()
    assert body["run_id"] == run_id
    assert body["event_count"] == 8
    assert body["pending_gates"] == [
        {
            "node_id": "authority-1",
            "gate_type": "authority_request",
            "prompt": "Grant docs write authority?",
            "expires_at": "2026-06-13T12:05:00+00:00",
            "requested_authority": ["repo:docs/**:write"],
            "target_node_id": "worker-docs",
            "target_region_id": "task-1",
        },
        {
            "node_id": "gate-1",
            "gate_type": "human_approval",
            "prompt": "Approve verified candidate?",
        },
    ]
    assert body["appeals"] == [{"node_id": "appeal-1", "state": "completed", "outcome": "rejected"}]
    assert body["review"] == {"ready": False, "blockers": ["review-1: merge_conflicts"]}


async def test_record_authority_decision_updates_decision_readback(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_decision_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "authority",
            "node_id": "authority-1",
            "expected_graph_position": expected_position,
            "decision": "granted",
            "decider": {"kind": "human", "id": "alice"},
            "scope": {"tools": ["graph_write"]},
            "expires_at": "2026-06-13T12:30:00+00:00",
            "reason": "Approved for bounded docs update.",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["graph_position"] == 11
    assert [event["event_type"] for event in body["events"]] == [
        "authority_decision_recorded",
        "output_record_accepted",
        "node_state_changed",
    ]
    decision_record = body["events"][1]["payload"]
    assert decision_record["record_id"] == "authority_decision-authority-1"
    assert decision_record["record_kind"] == "output"
    assert decision_record["record_type"] == "authority_decision"
    assert decision_record["producer_node_id"] == "authority-1"
    assert decision_record["port"] == "authority_decision"
    assert decision_record["schema"] == "AuthorityDecision"
    assert decision_record["run_id"] == run_id
    assert decision_record["graph_position"] == 10
    assert decision_record["value"] == {
        "decision": "granted",
        "decision_type": "authority",
        "decider": {"kind": "human", "id": "local-operator"},
        "scope": {"tools": ["graph_write"]},
        "expires_at": "2026-06-13T12:30:00+00:00",
        "reason": "Approved for bounded docs update.",
    }
    assert body["decision_view"]["pending_gates"] == [
        {
            "node_id": "gate-1",
            "gate_type": "human_approval",
            "prompt": "Approve verified candidate?",
        },
    ]

    readback = await client.get(f"/api/runs/{run_id}/graph/decisions")
    assert readback.status_code == 200
    assert readback.json()["pending_gates"] == body["decision_view"]["pending_gates"]


async def test_authority_deferral_is_resumable_and_rejects_stale_position(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_decision_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        first_position = await GraphEventStore(session).current_position(run_id)

    deferred = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "authority",
            "node_id": "authority-1",
            "expected_graph_position": first_position,
            "decision": "deferred",
            "decider": "operator label",
        },
    )
    assert deferred.status_code == 200, deferred.text
    assert [event["event_type"] for event in deferred.json()["events"]] == [
        "authority_decision_recorded"
    ]
    assert deferred.json()["decision_view"]["pending_gates"][0]["node_id"] == "gate-1"

    stale = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "authority",
            "node_id": "authority-1",
            "expected_graph_position": first_position,
            "decision": "granted",
            "decider": "operator label",
        },
    )
    assert stale.status_code == 409

    async with app.state.session_factory() as session:
        current_position = await GraphEventStore(session).current_position(run_id)
    resumed = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "authority",
            "node_id": "authority-1",
            "expected_graph_position": current_position,
            "decision": "granted",
            "decider": "operator label",
        },
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["events"][0]["event_type"] == "authority_decision_recorded"
    assert resumed.json()["events"][-1]["event_type"] == "node_state_changed"


async def test_approval_deferral_keeps_lease_until_a_later_approval(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_active_human_gate_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)

    deferred = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "approval",
            "node_id": "human-gate-1",
            "expected_graph_position": expected_position,
            "decision": "deferred",
            "decider": "reviewer label",
        },
    )
    assert deferred.status_code == 200, deferred.text
    deferred_event_types = [event["event_type"] for event in deferred.json()["events"]]
    assert deferred_event_types[0] == "approval_decision_recorded"
    assert "output_record_accepted" not in deferred_event_types
    assert "lease_released" not in deferred_event_types
    graph = await client.get(f"/api/runs/{run_id}/graph")
    assert graph.json()["node_states"]["human-gate-1"] == "running"
    scheduler = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    assert [lease["lease_id"] for lease in scheduler.json()["leases"]["active"]] == [
        "lease-human-gate-1"
    ]

    approved = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "approval",
            "node_id": "human-gate-1",
            "expected_graph_position": deferred.json()["graph_position"],
            "decision": "approved",
            "decider": "reviewer label",
        },
    )
    assert approved.status_code == 200, approved.text
    assert any(event["event_type"] == "lease_released" for event in approved.json()["events"])
    scheduler = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    assert scheduler.json()["scheduler"]["ready"] == ["worker-successor"]
    assert scheduler.json()["leases"]["active"] == []


async def test_rejected_oversight_fails_node_and_releases_lease_without_output(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    session_factory = app.state.session_factory
    await _save_run(session_factory, run_id)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event(
            "node_created",
            {"node_id": "oversight-running", "kind": "oversight", "state": "running"},
        ),
        _event(
            "lease_granted",
            {"lease_id": "lease-oversight", "node_id": "oversight-running", "generation": 1},
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "oversight",
            "node_id": "oversight-running",
            "expected_graph_position": expected_position,
            "decision": "rejected",
            "decider": "reviewer label",
        },
    )
    assert response.status_code == 200, response.text
    assert [event["event_type"] for event in response.json()["events"]] == [
        "oversight_decision_recorded",
        "node_state_changed",
        "lease_released",
    ]
    assert all(
        event["event_type"] != "output_record_accepted" for event in response.json()["events"]
    )
    graph = await client.get(f"/api/runs/{run_id}/graph")
    assert graph.json()["node_states"]["oversight-running"] == "failed"
    scheduler = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    assert scheduler.json()["leases"]["active"] == []


async def test_positive_oversight_verdict_completes_only_the_oversight_node(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    session_factory = app.state.session_factory
    await _save_run(session_factory, run_id)
    events = [
        _event("run_lifecycle_changed", {"to_state": "active"}),
        _event("node_created", {"node_id": "worker-running", "kind": "worker", "state": "running"}),
        _event(
            "node_created",
            {"node_id": "oversight-running", "kind": "oversight", "state": "running"},
        ),
        _event(
            "lease_granted",
            {"lease_id": "lease-oversight", "node_id": "oversight-running", "generation": 1},
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "oversight",
            "node_id": "oversight-running",
            "expected_graph_position": expected_position,
            "decision": "accepted",
            "decider": "reviewer label",
        },
    )

    assert response.status_code == 200, response.text
    assert [event["event_type"] for event in response.json()["events"]] == [
        "oversight_decision_recorded",
        "node_state_changed",
        "lease_released",
    ]
    graph = await client.get(f"/api/runs/{run_id}/graph")
    assert graph.json()["node_states"]["oversight-running"] == "completed"
    assert graph.json()["node_states"]["worker-running"] == "running"


async def test_record_authority_decision_binds_and_recomputes_active_scheduler(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_active_authority_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "authority",
            "node_id": "authority-1",
            "expected_graph_position": expected_position,
            "decision": "granted",
            "decider": {"kind": "human", "id": "alice"},
            "scope": {"tools": ["graph_write"]},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    event_types = [event["event_type"] for event in body["events"]]
    assert event_types[:5] == [
        "authority_decision_recorded",
        "output_record_accepted",
        "input_bound",
        "node_state_changed",
        "lease_released",
    ]
    assert "node_ready" in event_types
    assert body["events"][2]["payload"]["edge_id"] == "edge-authority-worker"
    assert body["events"][2]["payload"]["record_ids"] == ["authority_decision-authority-1"]
    assert body["events"][4]["payload"]["lease_id"] == "lease-authority-1"
    assert any(
        event["event_type"] == "node_ready" and event["payload"] == {"node_id": "worker-docs"}
        for event in body["events"]
    )

    scheduler = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    assert scheduler.status_code == 200
    scheduler_body = scheduler.json()
    assert scheduler_body["scheduler"]["ready"] == ["worker-docs"]
    assert scheduler_body["scheduler"]["blocked"] == []
    assert scheduler_body["leases"]["active"] == []


async def test_record_approval_decision_is_durable_and_releases_waiting_successor(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_active_human_gate_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "approval",
            "node_id": "human-gate-1",
            "expected_graph_position": expected_position,
            "decision": "approved",
            "decider": {"kind": "human", "id": "alice", "role": "operator"},
            "reason": "Reviewed output.",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    event_types = [event["event_type"] for event in body["events"]]
    assert event_types[:5] == [
        "approval_decision_recorded",
        "output_record_accepted",
        "input_bound",
        "node_state_changed",
        "lease_released",
    ]
    assert "node_ready" in event_types
    assert body["decision_view"]["pending_gates"] == []

    events = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=full")
    assert events.status_code == 200
    recorded = next(
        event for event in events.json() if event["event_type"] == "approval_decision_recorded"
    )
    assert recorded["payload"]["decision"] == "approved"
    assert recorded["payload"]["decider"] == {"kind": "human", "id": "local-operator"}
    assert recorded["payload"]["reason"] == "Reviewed output."
    async with app.state.session_factory() as session:
        durable_events = await GraphEventStore(session).read_run(run_id)
    durable_decision = next(
        event for event in durable_events if event.event_type == "approval_decision_recorded"
    )
    assert durable_decision.actor == Actor(
        kind=ActorKind.HUMAN, id="local-operator", role="operator"
    )

    readback = await client.get(f"/api/runs/{run_id}/graph/decisions")
    assert readback.status_code == 200
    assert readback.json()["pending_gates"] == []

    scheduler = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    assert scheduler.status_code == 200
    assert scheduler.json()["scheduler"]["ready"] == ["worker-successor"]
    assert scheduler.json()["leases"]["active"] == []

    before_rejection = (await client.get(f"/api/runs/{run_id}/graph")).json()
    rejected = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "approval",
            "node_id": "worker-successor",
            "expected_graph_position": body["graph_position"],
            "decision": "approved",
            "decider": {"kind": "human", "id": "alice", "role": "operator"},
        },
    )
    assert rejected.status_code == 409
    assert "approval decisions require gate or human_gate target" in rejected.text

    graph = await client.get(f"/api/runs/{run_id}/graph")
    assert graph.status_code == 200
    assert graph.json()["node_states"] == before_rejection["node_states"]
    assert graph.json()["leases"] == before_rejection["leases"]


async def test_record_rejected_approval_is_durable_and_dead_inputs_successor(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_active_human_gate_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "approval",
            "node_id": "human-gate-1",
            "expected_graph_position": expected_position,
            "decision": "rejected",
            "decider": {"kind": "human", "id": "alice", "role": "operator"},
            "reason": "Reviewed output is unsafe.",
        },
    )

    assert response.status_code == 200, response.text
    event_types = [event["event_type"] for event in response.json()["events"]]
    assert event_types[:3] == [
        "approval_decision_recorded",
        "node_state_changed",
        "lease_released",
    ]
    assert "output_record_accepted" not in event_types
    assert "input_bound" not in event_types
    assert "node_ready" not in event_types

    events = await client.get(f"/api/runs/{run_id}/graph/events?payload_mode=full")
    assert events.status_code == 200
    recorded = next(
        event for event in events.json() if event["event_type"] == "approval_decision_recorded"
    )
    assert recorded["payload"]["decision"] == "rejected"
    assert recorded["payload"]["reason"] == "Reviewed output is unsafe."

    graph = await client.get(f"/api/runs/{run_id}/graph")
    assert graph.status_code == 200
    assert graph.json()["node_states"]["human-gate-1"] == "failed"

    scheduler = await client.get(f"/api/runs/{run_id}/graph/scheduler")
    assert scheduler.status_code == 200
    assert scheduler.json()["scheduler"]["ready"] == []
    assert scheduler.json()["leases"]["active"] == []

    blockers = await client.get(f"/api/runs/{run_id}/graph/final-blockers")
    assert blockers.status_code == 503
    assert blockers.json()["detail"] == {
        "code": "read_model_unavailable",
        "run_id": run_id,
        "read_model": "graph_final_blockers_view",
        "current_position": response.json()["graph_position"],
        "reason": "missing_or_stale",
        "retryable": True,
    }

    assert await advance_graph_archival_maintenance_once(app) is True
    assert await advance_graph_archival_maintenance_once(app) is False

    blockers = await client.get(f"/api/runs/{run_id}/graph/final-blockers")
    assert blockers.status_code == 200
    final_blockers = blockers.json()["blockers"]
    assert any(
        blocker["kind"] == "dead_required_input" and blocker["node_id"] == "worker-successor"
        for blocker in final_blockers
    ), final_blockers


async def test_record_decision_rejects_invalid_decision_at_api_boundary(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_decision_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "authority",
            "node_id": "authority-1",
            "expected_graph_position": expected_position,
            "decision": "approved",
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert response.status_code == 422
    assert "decision for authority must be one of" in response.text


async def test_oversight_verdict_rejects_non_oversight_target(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-{uuid4().hex[:8]}"
    await _seed_decision_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "oversight",
            "node_id": "authority-1",
            "expected_graph_position": expected_position,
            "decision": "rejected",
            "decider": "operator label",
        },
    )

    assert response.status_code == 409
    assert "oversight decisions require oversight target" in response.text


async def test_record_decision_rejects_removed_decision_aliases_at_api_boundary(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    decision_type = "approval"
    decision = "defer"
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-invalid-{uuid4().hex[:8]}"
    await _seed_decision_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)

    response = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": decision_type,
            "node_id": "authority-1",
            "expected_graph_position": expected_position,
            "decision": decision,
            "decider": {"kind": "human", "id": "alice"},
        },
    )

    assert response.status_code == 422
    assert f"decision for {decision_type} must be one of" in response.text


async def test_record_decision_restores_http_field_constraints(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    invalid_fields = {"node_id": ""}
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-decisions-malformed-{uuid4().hex[:8]}"
    await _seed_decision_graph_run(app, run_id)
    payload: dict[str, object] = {
        "decision_type": "authority",
        "node_id": "authority-1",
        "decision": "granted",
        "decider": {"kind": "human", "id": "alice"},
    }
    payload.update(invalid_fields)

    response = await client.post(f"/api/runs/{run_id}/graph/decisions", json=payload)

    assert response.status_code == 422


async def test_decisions_endpoint_empty_for_non_graph_run(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"legacy-decisions-{uuid4().hex[:8]}"
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    await _save_run(session_factory, run_id)

    response = await client.get(f"/api/runs/{run_id}/graph/decisions")

    assert response.status_code == 200
    body = response.json()
    assert body["run_id"] == run_id
    assert body["event_count"] == 0
    assert body["pending_gates"] == []
    assert body["appeals"] == []
    assert body["review"] == {"ready": False, "blockers": []}


async def test_decision_audit_uses_signed_operator_subject(
    tmp_path: Path,
) -> None:
    app = create_app(
        db_path=str(tmp_path / "signed-operator.db"),
        routine_dirs=[],
        auth_disabled=False,
        jwt_secret="test-only-decision-secret",
    )
    await init_db(app.state.engine)
    run_id = f"signed-decisions-{uuid4().hex[:8]}"
    await _seed_active_human_gate_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)
    token = create_token(app.state.auth_config, subject="reviewer-42")
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            response = await client.post(
                f"/api/runs/{run_id}/graph/decisions",
                json={
                    "decision_type": "approval",
                    "node_id": "human-gate-1",
                    "expected_graph_position": expected_position,
                    "decision": "approved",
                    "decider": {"kind": "human", "id": "forged-client-claim"},
                },
            )
        assert response.status_code == 200, response.text
        async with app.state.session_factory() as session:
            durable_events = await GraphEventStore(session).read_run(run_id)
        recorded = next(
            event for event in durable_events if event.event_type == "approval_decision_recorded"
        )
        assert recorded.actor == Actor(kind=ActorKind.HUMAN, id="reviewer-42", role="operator")
        assert recorded.payload["decider"] == {"kind": "human", "id": "reviewer-42"}
    finally:
        await app.state.engine.dispose()


async def test_api_authority_denial_drives_to_terminal_failure(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
    git_repo: Path,
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"denied-drive-{uuid4().hex[:8]}"
    await _seed_active_authority_graph_run(app, run_id, repo_path=git_repo)
    async with app.state.session_factory() as session:
        expected_position = await GraphEventStore(session).current_position(run_id)
    denied = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "authority",
            "node_id": "authority-1",
            "expected_graph_position": expected_position,
            "decision": "denied",
            "decider": "operator",
            "reason": "Do not write docs.",
        },
    )
    assert denied.status_code == 200, denied.text

    async def create_service(session: AsyncSession) -> WorkflowService:
        return WorkflowService(session)

    outcome = await GraphRunDriver(app.state.session_factory, create_service).run(run_id)

    assert outcome.completed is False
    run = await client.get(f"/api/runs/{run_id}")
    assert run.status_code == 200
    assert run.json()["status"] == RunStatus.FAILED.value
    assert "authority_not_granted:authority-1" in run.json()["last_error"]


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("graph_decisions_api")
async def test_fleet_filters_only_actionable_approval_and_counts_fleet(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    prefix = f"fleet-{uuid4().hex[:8]}"
    await _seed_active_human_gate_graph_run(app, f"{prefix}-active")
    await _seed_decision_graph_run(app, f"{prefix}-future")

    response = await client.get("/api/runs/fleet", params={"search": prefix, "needs_input": "true"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total_count"] == 1
    assert [run["id"] for run in body["runs"]] == [f"{prefix}-active"]
    assert body["runs"][0]["pending_action_count"] == 1
    assert body["runs"][0]["pending_action_type"] == "approval"
    assert body["running_count"] >= 1
    pending = await client.get(f"/api/runs/{prefix}-active/pending-actions")
    assert pending.status_code == 200
    assert [item["action_type"] for item in pending.json()] == ["approval"]
    digest = (await client.get(f"/api/runs/{prefix}-active/evidence-digest")).json()
    assert digest["pending_action_count"] == 1
    assert "pending_action:approval" in digest["blockers"]
    future = (await client.get(f"/api/runs/{prefix}-future/evidence-digest")).json()
    assert future["pending_action_count"] == 0
    assert "pending_action:approval" not in future["blockers"]
    detail = (await client.get(f"/api/runs/{prefix}-active")).json()
    assert detail["pending_action_count"] == digest["pending_action_count"]
    async with app.state.session_factory() as session:
        position = await GraphEventStore(session).current_position(f"{prefix}-active")
    deferred = await client.post(
        f"/api/runs/{prefix}-active/graph/decisions",
        json={
            "decision_type": "approval",
            "node_id": "human-gate-1",
            "expected_graph_position": position,
            "decision": "deferred",
            "decider": "reviewer",
        },
    )
    assert deferred.status_code == 200
    assert [gate["node_id"] for gate in deferred.json()["decision_view"]["pending_gates"]] == [
        "human-gate-1"
    ]
    still_pending = await client.get(
        "/api/runs/fleet", params={"search": prefix, "needs_input": "true"}
    )
    assert still_pending.json()["total_count"] == 1
    deferred_digest = (await client.get(f"/api/runs/{prefix}-active/evidence-digest")).json()
    assert deferred_digest["pending_action_count"] == 1
    assert "pending_action:approval" in deferred_digest["blockers"]
    decision_context = await client.get(f"/api/runs/{prefix}-active/graph/decisions")
    assert [gate["node_id"] for gate in decision_context.json()["pending_gates"]] == [
        "human-gate-1"
    ]
    assert decision_context.json()["pending_gates"][0]["prompt"] == "Approve reviewed output?"
    assert decision_context.json()["pending_gates"][0]["options"] == ["approved", "rejected"]
    approved = await client.post(
        f"/api/runs/{prefix}-active/graph/decisions",
        json={
            "decision_type": "approval",
            "node_id": "human-gate-1",
            "expected_graph_position": deferred.json()["graph_position"],
            "decision": "approved",
            "decider": "reviewer",
        },
    )
    assert approved.status_code == 200
    after = await client.get("/api/runs/fleet", params={"search": prefix, "needs_input": "true"})
    assert after.json()["total_count"] == 0
    assert (await client.get(f"/api/runs/{prefix}-active/pending-actions")).json() == []
    resolved_digest = (await client.get(f"/api/runs/{prefix}-active/evidence-digest")).json()
    assert resolved_digest["pending_action_count"] == 0
    assert "pending_action:approval" not in resolved_digest["blockers"]


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("graph_decisions_api")
async def test_digest_identifies_each_simultaneous_approval(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"fleet-two-gates-{uuid4().hex[:8]}"
    await _seed_active_human_gate_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        position = await store.current_position(run_id)
        await store.append_events(
            run_id,
            position,
            [
                _event(
                    "node_created",
                    {
                        "node_id": "human-gate-2",
                        "kind": "human_gate",
                        "state": "running",
                        "gate_type": "human_approval",
                        "prompt": "Approve second?",
                    },
                ),
                _event(
                    "output_record_accepted",
                    {
                        "record_id": "decision-request-2",
                        "record_kind": "graph_record",
                        "record_type": "decision_request",
                        "producer_node_id": "human-gate-2",
                        "port": "decision_request",
                        "schema": "DecisionRequest",
                        "value": {
                            "decision_type": "approval",
                            "options": ["approved", "rejected"],
                            "consequence_summary": "Release second.",
                        },
                    },
                ),
                _event(
                    "lease_granted",
                    {"lease_id": "lease-human-gate-2", "node_id": "human-gate-2", "generation": 1},
                ),
            ],
        )
        await session.commit()
    fleet = (
        await client.get("/api/runs/fleet", params={"search": run_id, "needs_input": "true"})
    ).json()
    pending = (await client.get(f"/api/runs/{run_id}/pending-actions")).json()
    digest = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert fleet["runs"][0]["pending_action_count"] == 2
    assert digest["pending_action_count"] == 2
    assert digest["pending_actions_truncated"] is False
    assert (
        {item["task_id"] for item in digest["pending_actions"]}
        == {item["task_id"] for item in pending}
        == {"human-gate-1", "human-gate-2"}
    )


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("graph_decisions_api")
async def test_fleet_combines_filters_over_history_and_paginates(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    prefix = f"fleet-history-{uuid4().hex[:8]}"
    for suffix in ("old", "new", "other"):
        await _save_run(app.state.session_factory, f"{prefix}-{suffix}")
    async with app.state.session_factory() as session:
        for suffix in ("old", "new", "other"):
            row = await session.get(RunModel, f"{prefix}-{suffix}")
            assert row is not None
            row.routine_embedded = _routine().model_dump(mode="json")
        old = await session.get(RunModel, f"{prefix}-old")
        assert old is not None
        old.updated_at = datetime.now(timezone.utc) - timedelta(days=30)
        await session.commit()
    params = {"search": prefix, "repo_name": "HISTORY", "status": "draft", "limit": 1}
    first = (await client.get("/api/runs/fleet", params=params)).json()
    assert first["total_count"] == 3
    assert len(first["runs"]) == 1 and first["has_more"] is True
    last = (await client.get("/api/runs/fleet", params={**params, "offset": 2})).json()
    assert [run["id"] for run in last["runs"]] == [f"{prefix}-old"]
    assert last["has_more"] is False
    recent = (await client.get("/api/runs/fleet", params={**params, "recent_hours": 24})).json()
    assert recent["total_count"] == 2
    by_routine_name = await client.get(
        "/api/runs/fleet", params={"search": "Graph Decisions API Test Routine"}
    )
    assert by_routine_name.status_code == 200
    assert by_routine_name.json()["total_count"] >= 3


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("graph_decisions_api")
async def test_fleet_discloses_incomplete_attention_readback(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"fleet-unknown-{uuid4().hex[:8]}"
    await _seed_active_human_gate_graph_run(app, run_id)
    async with app.state.session_factory() as session:
        snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
        assert snapshot is not None
        decisions = dict(snapshot.decisions)
        contract = dict(decisions["_graph_read_contract"])
        collections = dict(contract["collections"])
        collections["decisions"] = {**collections["decisions"], "truncated": True}
        contract["collections"] = collections
        decisions["_graph_read_contract"] = contract
        snapshot.decisions = decisions
        await session.commit()
    result = await client.get("/api/runs/fleet", params={"search": run_id, "needs_input": "true"})
    assert result.status_code == 200
    assert result.json()["total_count"] == 0
    assert result.json()["unknown_attention_count"] == 1
    assert result.json()["attention_complete"] is False
    assert (await client.get(f"/api/runs/{run_id}/pending-actions")).status_code == 503
    digest = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert digest["pending_action_count"] is None
    assert digest["pending_actions"] is None
    assert "pending_action:approval" not in digest["blockers"]


@pytest.mark.graph_qualification
@pytest.mark.xdist_group("graph_decisions_api")
async def test_running_gate_without_accepted_request_is_unknown(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"fleet-no-request-{uuid4().hex[:8]}"
    await _save_run(app.state.session_factory, run_id)
    async with app.state.session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            0,
            [
                _event("run_lifecycle_changed", {"to_state": "active"}),
                _event(
                    "node_created", {"node_id": "gate", "kind": "human_gate", "state": "running"}
                ),
                _event("lease_granted", {"lease_id": "lease", "node_id": "gate", "generation": 1}),
            ],
        )
        await session.commit()
    response = await client.get("/api/runs/fleet", params={"search": run_id, "needs_input": "true"})
    assert response.status_code == 200
    assert response.json()["unknown_attention_count"] == 1
    assert response.json()["total_count"] == 0
