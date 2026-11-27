"""Integration tests for GET /api/runs/{run_id}/evidence-digest."""

from typing import Annotated, Any
from uuid import uuid4

import pytest
from fastapi import Depends
from httpx import AsyncClient
from sqlalchemy import delete, event, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config.enums import TaskStatus
from orchestrator.config.models import RoutineConfig
from orchestrator.api import build_run_evidence_digest_response
from orchestrator.api.deps import get_graph_run_lifecycle_service, get_session
from orchestrator.db import (
    GraphNodeDetailSummaryModel,
    GraphProjectionSnapshotModel,
    RunModel,
)
from tests.run_metadata_fixtures import persist_run_fixture
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    FakeClock,
    project_lease_view,
)
from orchestrator.graph_runtime import (
    GraphEventEnvelopeTooLargeError,
    GraphEventStore,
    GraphRunLifecycleService,
)
from orchestrator.graph_runtime.store import GRAPH_EVENT_PAYLOAD_BYTES
from orchestrator.state import Attempt, ModelTokenUsage
from orchestrator.state.factory import create_run_from_routine


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "run-evidence-digest-api",
            "name": "Run Evidence Digest API",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task Alpha",
                            "task_context": "Do not leak this prompt text.",
                            "verifier": {"rubric": [{"id": "req-1", "text": "Pass."}]},
                        },
                        {
                            "id": "task-2",
                            "title": "Task Beta",
                            "verifier": {"rubric": [{"id": "req-2", "text": "Pass."}]},
                        },
                    ],
                }
            ],
        }
    )


def _event(event_type: str, payload: dict[str, Any], position: int) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"{event_type}-{uuid4().hex}",
        run_id="placeholder",
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=FakeClock().now(),
        payload=payload,
    )


async def _save_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    with_metrics: bool = False,
) -> tuple[str, str]:
    run = create_run_from_routine(_routine(), repo_name=f"repo-{run_id}", source_branch="main")
    run.id = run_id

    if with_metrics:
        step = run.steps[0]
        step.tasks[0].status = TaskStatus.PENDING_USER_ACTION
        step.tasks[0].pending_action_type = "clarification"
        step.tasks[1].status = TaskStatus.COMPLETED
        attempt = Attempt(attempt_num=1)
        attempt.metrics.duration_ms = 777
        attempt.metrics.num_actions = 5
        attempt.token_usage_by_model = [
            ModelTokenUsage(
                model="gpt-4o",
                gen_ai_usage_input_tokens=11,
                gen_ai_usage_output_tokens=22,
                gen_ai_usage_cache_read_input_tokens=3,
                gen_ai_usage_cache_creation_input_tokens=4,
                cost_usd=0.000067,
            )
        ]
        step.tasks[0].attempts = [attempt]
    async with session_factory() as session:
        await persist_run_fixture(session, run)
        await session.commit()
    return run.steps[0].id, run.steps[0].tasks[0].id


async def _seed_graph_run(app: Any, run_id: str) -> tuple[str, str]:
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    step_id, task_id = await _save_run(session_factory, run_id, with_metrics=True)

    events = [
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
            "node_created",
            {
                "node_id": "node-b",
                "kind": "worker",
                "role": "builder",
                "state": "planned",
                "title": "Task Beta worker",
            },
            3,
        ),
        _event(
            "node_deferred",
            {"node_id": "node-b", "reason": "resource_conflict:write:write"},
            4,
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
            5,
        ),
        _event(
            "node_deferred",
            {"node_id": "node-c", "reason": "gate_not_approved:gate-c"},
            6,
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
            7,
        ),
    ]

    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.commit()

    return step_id, task_id


async def test_evidence_digest_legacy_run_is_empty_for_graph_fields(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"legacy-digest-{uuid4().hex[:8]}"
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    await _save_run(session_factory, run_id)

    response = await client.get(f"/api/runs/{run_id}/evidence-digest")

    assert response.status_code == 200
    body = response.json()
    assert body["run_id"] == run_id
    assert body["is_graph_backed"] is False
    assert body["graph_position"] == 0
    assert body["graph_state"] is None
    assert body["runner_capability_status"] == "unavailable"
    assert body["effort_accounting"] is None
    assert body["pending_control_signals"] == []
    assert body["scheduler"] == {
        "graph_event_count": 0,
        "ready_count": 0,
        "blocked_count": 0,
        "waiting_resource_count": 0,
        "waiting_gate_count": 0,
        "active_lease_count": 0,
        "suspended_lease_count": 0,
    }
    assert body["representative_nodes"] == []
    assert body["blockers"] == []


async def test_evidence_digest_graph_run_limits_nodes_and_hides_evidence(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"graph-digest-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)

    response = await client.get(
        f"/api/runs/{run_id}/evidence-digest?max_nodes=2&include_node_evidence=false",
    )

    assert response.status_code == 200
    body = response.json()
    run_resp = (await client.get(f"/api/runs/{run_id}")).json()
    assert body["is_graph_backed"] is True
    assert body["scheduler"]["graph_event_count"] == 7
    assert len(body["representative_nodes"]) <= 2
    assert body["representative_nodes"][0]["node_id"] == "node-a"
    assert body["representative_nodes"][0]["evidence_summary"] is None
    assert body["representative_nodes"][0]["blockers"] == []
    assert body["representative_nodes"][1]["node_id"] == "node-b"
    assert body["representative_nodes"][1]["evidence_summary"] is None
    assert "scheduler:waiting_resources:node-b:resource_conflict:write:write" in body["blockers"]
    assert "scheduler:blocked:node-review:blocked" in body["blockers"]
    assert "graph_review:node-review: final invariant blocked" in body["blockers"]
    assert body["metrics"]["total_tokens_read"] == run_resp["total_tokens_read"]
    assert body["metrics"]["total_tokens_write"] == run_resp["total_tokens_write"]
    assert body["metrics"]["total_tokens_cache"] == run_resp["total_tokens_cache"]
    assert body["metrics"]["total_duration_ms"] == run_resp["total_duration_ms"]
    assert body["metrics"]["total_num_actions"] == run_resp["total_num_actions"]
    assert body["metrics"]["estimated_cost_usd"] == run_resp["estimated_cost_usd"]


async def test_operator_digest_distinguishes_queued_lifecycle_intent_and_graph_facts(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"operator-digest-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        await session.execute(
            update(RunModel)
            .where(RunModel.id == run_id)
            .values(status="active", runner_type="openhands_docker")
        )
        await GraphEventStore(session).append_events(
            run_id,
            7,
            [
                _event(
                    "run_lifecycle_changed",
                    {
                        "command_type": "start_run",
                        "from_state": "planned",
                        "to_state": "active",
                        "trigger": "operator",
                    },
                    8,
                )
            ],
        )
        await session.commit()

    initial = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    app.state.signal_transport = None
    pause_response = await client.post(f"/api/runs/{run_id}/pause")
    assert pause_response.status_code == 202
    assert pause_response.json()["status"] == "stopping"

    response = await client.get(f"/api/runs/{run_id}/evidence-digest")

    assert response.status_code == 200
    digest = response.json()
    assert digest["status"] == "stopping"
    assert digest["graph_state"] == "active"
    assert digest["graph_position"] == initial["graph_position"]
    assert [signal["signal_type"] for signal in digest["pending_control_signals"]] == ["pause"]
    assert digest["pending_control_signals_truncated"] is False
    assert isinstance(digest["pending_control_signals"][0]["signal_id"], int)
    assert isinstance(digest["pending_control_signals"][0]["created_at"], str)
    assert digest["runner_capability_status"] == "unsupported"
    assert "scheduler:blocked:node-review:blocked" in digest["blockers"]
    assert digest["effort_accounting"]["run_allowance_configured"] is False
    assert digest["effort_accounting"]["remaining_run_allowance"] is None

    stale_view_position = digest["graph_position"]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(
            run_id,
            stale_view_position,
            [
                _event(
                    "node_created",
                    {"node_id": "late-node", "kind": "worker", "state": "planned"},
                    stale_view_position + 1,
                )
            ],
        )
        await session.commit()
    refreshed = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert refreshed["graph_position"] > stale_view_position
    stale_write = await client.post(
        f"/api/runs/{run_id}/graph/decisions",
        json={
            "decision_type": "authority",
            "node_id": "missing-node",
            "expected_graph_position": stale_view_position,
            "decision": "granted",
            "decider": {"kind": "human", "id": "operator"},
            "scope": {"tools": ["graph_write"]},
            "expires_at": "2026-09-25T12:00:00+00:00",
            "reason": "Operator status stale-token check.",
        },
    )
    assert stale_write.status_code == 409
    assert "stale graph position" in stale_write.json()["detail"]

    async with session_factory() as session:
        await session.execute(
            update(RunModel).where(RunModel.id == run_id).values(runner_type="retired")
        )
        await session.commit()
    retired = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
    assert retired["runner_capability_status"] == "unavailable"


async def test_evidence_digest_validates_query_params(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"params-digest-{uuid4().hex[:8]}"
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    await _save_run(session_factory, run_id)

    low = await client.get(f"/api/runs/{run_id}/evidence-digest?max_nodes=0")
    high = await client.get(f"/api/runs/{run_id}/evidence-digest?max_nodes=11")

    assert low.status_code == 422
    assert high.status_code == 422


async def test_evidence_digest_uses_current_snapshot_and_bounded_node_windows(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Current graph history uses bounded selected-node payload windows."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"bounded-digest-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory

    async with session_factory() as session:
        store = GraphEventStore(session)
        position = await store.current_position(run_id)
        output_events = [
            _event(
                "output_record_accepted",
                {
                    "record_id": f"bounded-output-{index}",
                    "record_kind": "output",
                    "record_type": "fan_out_inputs",
                    "producer_node_id": "node-a",
                    "port": "candidate",
                    "schema": "ImplementationCandidate",
                    "value": {"summary": "small"},
                },
                position + index,
            )
            for index in range(1, 24)
        ]
        await store.append_events(run_id, position, output_events)
        position = await store.current_position(run_id)
        await store.append_events(
            run_id,
            position,
            [
                _event(
                    "node_created",
                    {
                        "node_id": f"z-extra-{offset}",
                        "kind": "worker",
                        "role": "builder",
                        "state": "planned",
                    },
                    position + offset,
                )
                for offset in range(1, 251)
            ],
        )
        await session.commit()

    statements: list[str] = []
    all_statements: list[str] = []

    def capture_payload_reads(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: Any,
    ) -> None:
        normalized = statement.lower()
        all_statements.append(normalized)
        if "select" in normalized and "events_v2" in normalized and "payload" in normalized:
            statements.append(normalized)

    engine = app.state.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture_payload_reads)
    try:
        response = await client.get(f"/api/runs/{run_id}/evidence-digest?max_nodes=2")
    finally:
        event.remove(engine, "before_cursor_execute", capture_payload_reads)

    assert response.status_code == 200
    body = response.json()
    assert [node["node_id"] for node in body["representative_nodes"]] == ["node-a", "node-b"]
    node_a = body["representative_nodes"][0]
    assert node_a["title"] == "Task Alpha worker"
    assert node_a["evidence_status"] == "partial"
    assert "outputs=19" in node_a["evidence_summary"]
    assert body["graph_facts_status"] == "partial"
    # Payload rows are read only through limited selected-node windows. Compact
    # indexed count/group aggregates are allowed; full history is not returned.
    assert statements
    assert all(
        "limit" in statement or "group by" in statement or "count(" in statement
        for statement in statements
    ), statements
    # Task structure now shares the detail endpoint's bounded maintained
    # snapshot. Full execution checkpoints and event replay remain forbidden.
    checkpoint_reads = [
        statement for statement in all_statements if "graph_projection_checkpoints" in statement
    ]
    assert all(
        "position" in statement and "envelope" not in statement for statement in checkpoint_reads
    )
    snapshot_reads = [
        statement for statement in all_statements if "from graph_projection_snapshots" in statement
    ]
    assert snapshot_reads
    assert all(
        "where graph_projection_snapshots.run_id =" in statement for statement in snapshot_reads
    )


async def test_oversized_graph_evidence_is_rejected_without_corrupting_digest(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Rejected oversized evidence leaves supported current readback intact."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"utf8-bounded-digest-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory

    async with session_factory() as session:
        store = GraphEventStore(session)
        position = await store.current_position(run_id)
        oversized_event = _event(
            "output_record_accepted",
            {
                "record_id": "utf8-over-cap-output",
                "record_kind": "output",
                "record_type": "fan_out_inputs",
                "producer_node_id": "node-a",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                # Byte size, rather than Unicode code-point count, enforces the cap.
                "value": {"summary": "é" * (GRAPH_EVENT_PAYLOAD_BYTES // 2 + 1)},
            },
            position + 1,
        ).model_copy(update={"run_id": run_id})
        with pytest.raises(GraphEventEnvelopeTooLargeError):
            await store.append_events(run_id, position, [oversized_event])
        assert await store.current_position(run_id) == position
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/evidence-digest?max_nodes=1")

    assert response.status_code == 200
    node = response.json()["representative_nodes"][0]
    assert node["node_id"] == "node-a"
    assert node["evidence_status"] == "complete"
    assert "é" * 50 not in response.text


async def test_evidence_digest_graph_history_without_snapshot_uses_bounded_read_models(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"missing-snapshot-{uuid4().hex[:8]}"
    await _seed_graph_run(app, run_id)
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    async with session_factory() as session:
        snapshot = await session.get(GraphProjectionSnapshotModel, run_id)
        assert snapshot is not None
        await session.delete(snapshot)
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/evidence-digest")

    assert response.status_code == 200
    body = response.json()
    assert body["is_graph_backed"] is True
    assert body["graph_facts_status"] == "partial"
    assert [node["node_id"] for node in body["representative_nodes"]] == [
        "node-a",
        "node-b",
        "node-c",
    ]


async def test_digest_lease_counts_match_projection_lifecycle_semantics(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Terminal lease facts must supersede grants in the compact SQL window."""
    _client, _drain, _, _, app = _shared_app_fixture
    run_id = f"digest-leases-{uuid4().hex[:8]}"
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    lifecycle = [
        ("lease_granted", {"lease_id": "active", "node_id": "node-active"}),
        ("lease_granted", {"lease_id": "renewed", "node_id": "node-renewed"}),
        ("lease_renewed", {"lease_id": "renewed", "node_id": "node-renewed"}),
        ("lease_granted", {"lease_id": "released", "node_id": "node-released"}),
        ("lease_released", {"lease_id": "released", "node_id": "node-released"}),
        ("lease_granted", {"lease_id": "revoked", "node_id": "node-revoked"}),
        ("lease_revoked", {"lease_id": "revoked", "node_id": "node-revoked"}),
        ("lease_granted", {"lease_id": "expired", "node_id": "node-expired"}),
        ("lease_expired", {"lease_id": "expired", "node_id": "node-expired"}),
        ("lease_granted", {"lease_id": "suspended", "node_id": "node-suspended"}),
        ("lease_suspended", {"lease_id": "suspended", "node_id": "node-suspended"}),
        ("lease_granted", {"lease_id": "old", "node_id": "node-reused"}),
        ("lease_released", {"lease_id": "old", "node_id": "node-reused"}),
        ("lease_granted", {"lease_id": "new", "node_id": "node-reused"}),
    ]
    events = [
        _event(event_type, payload, index)
        for index, (event_type, payload) in enumerate(lifecycle, 1)
    ]
    async with session_factory() as session:
        stored = await GraphEventStore(session).append_events(run_id, 0, events)
        digest = await GraphEventStore(session).read_evidence_digest_read_model(run_id, max_nodes=3)
        await session.commit()

    lease_view = project_lease_view(stored)
    assert digest.active_lease_count == len(lease_view["active"])
    assert digest.suspended_lease_count == len(lease_view["suspended"])
    assert digest.active_lease_count == 3  # active, renewed, and distinct new identity
    assert digest.suspended_lease_count == 1


async def test_digest_fallback_deduplicates_node_created_enrichments_before_limit(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """A repeated enrichment must not consume another representative slot."""
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"fallback-digest-{uuid4().hex[:8]}"
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    await _save_run(session_factory, run_id)
    events = [
        _event(
            "node_created",
            {"node_id": "node-a", "kind": "worker", "state": "planned", "title": "First"},
            1,
        ),
        _event("node_state_changed", {"node_id": "node-a", "new_state": "running"}, 2),
        _event(
            "node_created",
            {
                "node_id": "node-a",
                "kind": "worker",
                "role": "builder",
                "state": "planned",
                "title": "Current",
            },
            3,
        ),
        _event(
            "node_created",
            {
                "node_id": "node-b",
                "kind": "worker",
                "role": "coder",
                "state": "ready",
                "title": "Beta",
            },
            4,
        ),
        _event(
            "node_created",
            {
                "node_id": "node-c",
                "kind": "worker",
                "role": "coder",
                "state": "planned",
                "title": "Gamma",
            },
            5,
        ),
    ]
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        await session.execute(
            delete(GraphNodeDetailSummaryModel).where(GraphNodeDetailSummaryModel.run_id == run_id)
        )
        await session.commit()

    response = await client.get(f"/api/runs/{run_id}/evidence-digest?max_nodes=3")

    assert response.status_code == 200
    nodes = response.json()["representative_nodes"]
    assert [node["node_id"] for node in nodes] == ["node-a", "node-b", "node-c"]
    assert nodes[0]["role"] == "builder"
    assert nodes[0]["state"] == "running"
    assert nodes[0]["title"] == "Current"


async def test_digest_blockers_dedupe_node_created_enrichments_before_cap(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """More than the blocker cap of one node's enrichments cannot hide another node."""
    _client, _drain, _, _, app = _shared_app_fixture
    run_id = f"blocker-digest-{uuid4().hex[:8]}"
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    events = [
        _event(
            "node_created",
            {
                "node_id": "node-a",
                "kind": "worker",
                "state": "blocked",
                "title": f"enrichment-{index}",
            },
            index,
        )
        for index in range(1, 102)
    ]
    events.append(
        _event(
            "node_created",
            {"node_id": "node-b", "kind": "worker", "state": "blocked", "title": "Beta"},
            102,
        )
    )
    async with session_factory() as session:
        await GraphEventStore(session).append_events(run_id, 0, events)
        digest = await GraphEventStore(session).read_evidence_digest_read_model(run_id, max_nodes=3)
        await session.commit()

    assert digest.blockers == (
        "scheduler:blocked:node-a:blocked",
        "scheduler:blocked:node-b:blocked",
    )


async def test_bounded_store_evidence_keeps_latest_lease_lifecycle_for_presenter(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    """Newest-first SQL evidence must not be overwritten by the old grant."""
    _client, _drain, _, _, app = _shared_app_fixture
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    terminal_cases = ("lease_released", "lease_revoked", "lease_expired")
    for terminal_type in terminal_cases:
        run_id = f"digest-evidence-{terminal_type}-{uuid4().hex[:8]}"
        run = create_run_from_routine(_routine(), repo_name="repo", source_branch="main")
        run.id = run_id

        events = [
            _event(
                "node_created",
                {"node_id": "node-a", "kind": "worker", "state": "running", "title": "A"},
                1,
            ),
            _event("lease_granted", {"lease_id": "lease-a", "node_id": "node-a"}, 2),
            _event(terminal_type, {"lease_id": "lease-a"}, 3),
        ]
        async with session_factory() as session:
            stored = await GraphEventStore(session).append_events(run_id, 0, events)
            bounded = await GraphEventStore(session).read_bounded_node_evidence(run_id, ("node-a",))
            await session.commit()
        evidence = bounded.events_by_node["node-a"]
        assert [event.event_type for event in evidence[:3]] == [
            "node_created",
            terminal_type,
            "lease_granted",
        ]
        digest = build_run_evidence_digest_response(
            run,
            stored,
            evidence_by_node=bounded.events_by_node,
            associated_lease_ids_by_node=bounded.lease_ids_by_node,
        )
        assert project_lease_view(stored)["active"] == []
        assert "lease=terminal" in (digest.representative_nodes[0].evidence_summary or "")

    run_id = f"digest-evidence-suspended-{uuid4().hex[:8]}"
    run = create_run_from_routine(_routine(), repo_name="repo", source_branch="main")
    run.id = run_id

    events = [
        _event("node_created", {"node_id": "node-a", "kind": "worker", "state": "running"}, 1),
        _event("lease_granted", {"lease_id": "lease-a", "node_id": "node-a"}, 2),
        _event("lease_renewed", {"lease_id": "lease-a", "node_id": "node-a"}, 3),
        _event("lease_suspended", {"lease_id": "lease-a", "node_id": "node-a"}, 4),
    ]
    async with session_factory() as session:
        stored = await GraphEventStore(session).append_events(run_id, 0, events)
        bounded = await GraphEventStore(session).read_bounded_node_evidence(run_id, ("node-a",))
        await session.commit()
    digest = build_run_evidence_digest_response(
        run, stored, evidence_by_node=bounded.events_by_node
    )
    assert len(project_lease_view(stored)["suspended"]) == 1
    assert "lease=suspended" in (digest.representative_nodes[0].evidence_summary or "")


async def test_bounded_evidence_lease_identity_cap_marks_lease_unavailable(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    _client, _drain, _, _, app = _shared_app_fixture
    session_factory: async_sessionmaker[AsyncSession] = app.state.session_factory
    run_id = f"digest-lease-cap-{uuid4().hex[:8]}"
    run = create_run_from_routine(_routine(), repo_name="repo", source_branch="main")
    run.id = run_id

    events = [
        _event("node_created", {"node_id": "node-a", "kind": "worker", "state": "running"}, 1),
        *[
            _event(
                "lease_granted",
                {"lease_id": f"lease-{index}", "node_id": "node-a"},
                index + 2,
            )
            for index in range(21)
        ],
        _event("lease_released", {"lease_id": "lease-0"}, 23),
    ]
    async with session_factory() as session:
        stored = await GraphEventStore(session).append_events(run_id, 0, events)
        bounded = await GraphEventStore(session).read_bounded_node_evidence(run_id, ("node-a",))
        await session.commit()

    assert "node-a" in bounded.truncated_node_ids
    # The authoritative projection can see the old terminal fact, but the
    # bounded identity set deliberately cannot claim that its selected window
    # covers every lease identity.
    assert all(entry["lease_id"] != "lease-0" for entry in project_lease_view(stored)["active"])
    digest = build_run_evidence_digest_response(
        run,
        stored,
        evidence_by_node=bounded.events_by_node,
        associated_lease_ids_by_node=bounded.lease_ids_by_node,
        partial_evidence_node_ids=bounded.truncated_node_ids,
    )
    assert digest.representative_nodes[0].evidence_status == "partial"
    assert "lease=unavailable" in (digest.representative_nodes[0].evidence_summary or "")


@pytest.mark.graph_qualification
async def test_digest_paginates_more_than_one_hundred_action_identities(
    _shared_app_fixture: tuple[AsyncClient, Any, Any, Any, Any],
) -> None:
    client, _drain, _, _, app = _shared_app_fixture
    run_id = f"digest-actions-page-{uuid4().hex}"
    await _save_run(app.state.session_factory, run_id)

    class ScriptedActionsService(GraphRunLifecycleService):
        async def read_actionable_actions(self, run_id: str) -> list[dict[str, Any]] | None:
            return [
                {"task_id": f"task-{index}", "step_id": "step", "action_type": "approval"}
                for index in range(101)
            ]

    async def scripted_service(
        session: Annotated[AsyncSession, Depends(get_session)],
    ) -> GraphRunLifecycleService:
        return ScriptedActionsService(session)

    app.dependency_overrides[get_graph_run_lifecycle_service] = scripted_service
    try:
        first = (await client.get(f"/api/runs/{run_id}/evidence-digest")).json()
        assert first["pending_action_count"] == 101
        assert len(first["pending_actions"]) == 100
        assert first["pending_actions_truncated"] is True
        assert first["pending_actions_next_offset"] == 100
        second = (
            await client.get(
                f"/api/runs/{run_id}/evidence-digest",
                params={"pending_actions_offset": first["pending_actions_next_offset"]},
            )
        ).json()
        assert second["pending_action_count"] == 101
        assert [action["task_id"] for action in second["pending_actions"]] == ["task-100"]
        assert second["pending_actions_next_offset"] is None
        assert "pending_action:approval" in second["blockers"]
        invalid = await client.get(f"/api/runs/{run_id}/evidence-digest?pending_actions_offset=-1")
        assert invalid.status_code == 422
    finally:
        del app.dependency_overrides[get_graph_run_lifecycle_service]
