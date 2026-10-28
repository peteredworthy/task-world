"""Test bridge: send UI-emitted decision bodies through a seeded graph ASGI route.

Accepts a JSON array of cases, each an array of request body strings, on stdin.
Each case gets isolated in-memory state. It opens no socket or persistent DB
and reports both HTTP responses and durable graph readback.
"""

import asyncio
import json
import logging
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app
from orchestrator.config import GlobalConfig, PathsConfig, RoutineConfig
from orchestrator.db import init_db
from orchestrator.workflow import WorkflowService
from orchestrator.graph import Actor, ActorKind, EventEnvelope, FakeClock
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.state import create_run_from_routine


RUN_ID = "run-1"


def _event(event_type: str, payload: dict[str, object]) -> EventEnvelope:
    return EventEnvelope(
        event_id=str(uuid4()),
        run_id=RUN_ID,
        position=-1,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.CONTROLLER),
        timestamp=FakeClock().now(),
        payload=payload,
    )


async def _seed_active_human_gate(app: FastAPI) -> int:
    routine = RoutineConfig.model_validate(
        {
            "id": "ui-decision-contract",
            "name": "UI decision contract",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task 1",
                            "task_context": "Exercise the decision route.",
                            "verifier": {"rubric": [{"id": "req-1", "text": "Correct."}]},
                        }
                    ],
                }
            ],
        }
    )
    run = create_run_from_routine(
        routine, repo_name="ui-decision-contract-repo", source_branch="main"
    )
    run.id = RUN_ID

    async with app.state.session_factory() as session:
        await WorkflowService(session).create_run(run)
        await session.commit()

    events = [
        _event(
            "run_lifecycle_changed",
            {
                "to_state": "active",
                "from_state": "queued",
                "command_type": "fixture_transition",
                "trigger": "fixture_transition",
            },
        ),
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
            {"lease_id": "lease-human-gate-1", "node_id": "human-gate-1", "generation": 1},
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
    async with app.state.session_factory() as session:
        store = GraphEventStore(session)
        await store.append_events(RUN_ID, 0, events)
        await session.commit()
        return await store.current_position(RUN_ID)


async def _run_case(bodies: list[str]) -> dict[str, object]:
    with TemporaryDirectory() as base:
        root = Path(base)
        config = GlobalConfig(
            paths=PathsConfig(
                repos_dir=str(root / "repos"),
                worktrees_dir=str(root / "worktrees"),
            )
        )
        app = create_app(
            db_path=":memory:",
            routine_dirs=[],
            auth_disabled=True,
            spawn_agents=False,
            global_config=config,
            artifact_project_root=root,
        )
        await init_db(app.state.engine)
        try:
            seed_position = await _seed_active_human_gate(app)
            results = []
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                for body in bodies:
                    response = await client.post(
                        f"/api/runs/{RUN_ID}/graph/decisions",
                        content=body,
                        headers={"Content-Type": "application/json"},
                    )
                    results.append(
                        {
                            "status": response.status_code,
                            "body": response.json(),
                        }
                    )
                readback = await client.get(f"/api/runs/{RUN_ID}/graph/decisions")
            async with app.state.session_factory() as session:
                durable = await GraphEventStore(session).read_run(RUN_ID)
            decisions = [
                {
                    "decision": event.payload.get("decision"),
                    "reason": event.payload.get("reason"),
                    "actor_kind": event.actor.kind.value,
                    "actor_id": event.actor.id,
                }
                for event in durable
                if event.event_type == "approval_decision_recorded"
            ]
            return {
                "seed_position": seed_position,
                "responses": results,
                "decisions": decisions,
                "readback": readback.json(),
            }
        finally:
            await app.state.engine.dispose()


async def main() -> None:
    cases = json.load(sys.stdin)
    if not isinstance(cases, list) or not all(
        isinstance(bodies, list) and all(isinstance(body, str) for body in bodies)
        for bodies in cases
    ):
        raise ValueError("Expected a JSON array of cases containing request body strings")

    logging.disable(logging.CRITICAL)
    results = [await _run_case(bodies) for bodies in cases]
    print("DECISION_CONTRACT_RESULT=" + json.dumps(results))


if __name__ == "__main__":
    asyncio.run(main())
