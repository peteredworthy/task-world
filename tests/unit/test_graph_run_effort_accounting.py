from __future__ import annotations

from datetime import UTC, datetime

import pytest

from orchestrator.db import (
    RunModel,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    GraphProjection,
    reduce_event,
    initial_projection,
)
from orchestrator.graph_runtime import GraphEventStore


def _event(event_type: str, payload: dict[str, object], position: int) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"effort-{position}",
        run_id="run-effort",
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=datetime(2026, 9, 24, tzinfo=UTC),
        payload=payload,
    )


@pytest.mark.asyncio
async def test_run_effort_accounting_is_typed_durable_and_reports_unknown_allowance() -> None:
    engine = create_engine(":memory:")
    await init_db(engine)
    sessions = create_session_factory(engine)

    node = _event("node_created", {"node_id": "worker-1", "kind": "worker", "state": "ready"}, 1)
    projection = reduce_event(initial_projection(), node)
    state_data = projection.model_dump(mode="python")
    state_data["execution"]["attempts_by_execution_id"] = {
        execution_id: {
            "execution_id": execution_id,
            "state": "baseline_captured",
            "baseline_snapshot_id": "baseline-1",
            "baseline_tree_sha": "a" * 40,
            "baseline_boundary_hash": "b" * 64,
            "node_id": "worker-1",
            "lease_id": f"lease-{execution_id}",
            "lease_generation": 1,
        }
        for execution_id in ("execution-1", "execution-2", "execution-3")
    }
    projection = GraphProjection.model_validate(state_data)
    rejection_template: dict[str, object] = {
        "node_id": "worker-1",
        "lease_generation": 1,
        "answer_attempt_id": "attempt",
        "delivery_id": "b" * 64,
        "transport_channel": "codex_dynamic_tool",
        "transport_session_id": "session",
        "transport_request_id": "request",
        "answer_sha256": "a" * 64,
        "failure_diagnostic": {
            "category": "candidate_check",
            "code": "submit.candidate_check_failed",
            "message": "typed check failed",
            "next_action": "correct_answer",
            "correction_allowed": True,
        },
        "rejection_evidence": {
            "category": "candidate_check_failed",
            "command": "uv run pytest tests/test_api.py",
            "command_source": "acceptance check",
            "command_sha256": "c" * 64,
            "exit_code": 1,
            "timed_out": False,
            "failed_test_ids": ["tests/test_api.py::test_create"],
            "final_diagnostic": "typed check failed",
        },
    }
    events = [
        _event(
            "decision_answer_rejected",
            {
                **rejection_template,
                "execution_id": f"execution-{index}",
                "lease_id": f"lease-execution-{index}",
            },
            index,
        )
        for index in (1, 2)
    ]
    events.append(
        _event(
            "decision_answer_rejected",
            {
                **{
                    key: value
                    for key, value in rejection_template.items()
                    if key != "rejection_evidence"
                },
                "execution_id": "execution-3",
                "lease_id": "lease-execution-3",
            },
            3,
        )
    )
    events.append(
        _event(
            "node_usage_recorded",
            {
                "node_id": "worker-1",
                "node_kind": "worker",
                "execution_id": "execution-1",
                "usage_index": 0,
                "usage_count": 1,
                "usage_key": "execution-1:0",
                "model": "model-a",
                "gen_ai_usage_input_tokens": 100,
                "gen_ai_usage_output_tokens": 25,
                "cost_usd": 0.25,
                "rate_missing": False,
            },
            4,
        )
    )
    events.append(
        _event(
            "clarification_requested",
            {
                "request_id": "clarification-1",
                "node_id": "worker-1",
                "task_id": "task-1",
                "execution_id": "execution-1",
                "attempt_num": 1,
                "questions": [{"id": "q1", "question": "Which API?", "question_type": "free_text"}],
            },
            5,
        )
    )
    try:
        async with sessions() as session:
            session.add(
                RunModel(
                    id="run-effort",
                    repo_name="repo",
                    status="active",
                    created_at=datetime(2026, 9, 24, tzinfo=UTC),
                    updated_at=datetime(2026, 9, 24, tzinfo=UTC),
                )
            )
            await session.flush()
            await GraphEventStore(session).append_events(
                "run-effort", 0, events, authoritative_projection=projection
            )
            await session.commit()

        async with sessions() as replacement_session:
            accounting = await GraphEventStore(replacement_session).run_effort_accounting(
                "run-effort"
            )

        assert accounting.run_id == "run-effort"
        assert accounting.clarification_request_count == 1
        assert accounting.decision_rejection_count == 3
        assert accounting.semantic_correction_rejection_count == 2
        assert accounting.rejection_category_unknown_count == 1
        assert accounting.recovery_request_count == 0
        assert accounting.usage_event_count == 1
        assert accounting.usage_execution_count == 1
        assert accounting.total_reported_tokens == 125
        assert accounting.reported_cost_usd == 0.25
        assert accounting.repeated_failures[0].count == 2
        assert (
            accounting.repeated_failures[0].disposition == "repeated_failure_observed_no_run_policy"
        )
        assert accounting.run_allowance_configured is False
        assert accounting.remaining_run_allowance is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_run_effort_accounting_reads_configured_start_allowance() -> None:
    engine = create_engine(":memory:")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            session.add(
                RunModel(
                    id="run-budgeted",
                    repo_name="repo",
                    status="active",
                    config={"graph_execution_budget": {"max_runner_starts": 16}},
                    created_at=datetime(2026, 9, 24, tzinfo=UTC),
                    updated_at=datetime(2026, 9, 24, tzinfo=UTC),
                )
            )
            await session.commit()

        async with sessions() as session:
            accounting = await GraphEventStore(session).run_effort_accounting("run-budgeted")

        assert accounting.run_allowance_configured is True
        assert accounting.runner_execution_count == 0
        assert accounting.remaining_run_allowance == 16
    finally:
        await engine.dispose()
