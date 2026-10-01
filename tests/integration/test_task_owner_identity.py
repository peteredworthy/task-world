"""Task identity survives real run creation, graph seeding and bounded API reads."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import AsyncClient

from orchestrator.api import advance_graph_archival_maintenance_once
from orchestrator.config import RoutineConfig
from orchestrator.db import create_wired_event_store_v2
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    leases_view,
    task_region_id,
    validate_graph_routine,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphEventStore,
    request_graph_clarification,
    seed_run,
)
from orchestrator.workflow import ClarificationQuestion, EventSignalTransport, SignalQueue
from tests.unit.test_task_owner_identity import collision_routine


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_colliding_owner_spellings_seed_and_read_as_distinct_tasks(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any], git_repo: Path
) -> None:
    client, _, _, _, app = _shared_app_fixture
    routine = collision_routine()
    body = {
        "routine_embedded": routine.model_dump(mode="json"),
        "repo_name": git_repo.name,
        "branch": "main",
    }
    response = await client.post("/api/runs", json=body)
    assert response.status_code == 201, response.text
    run_id = response.json()["id"]
    clock, ids = FakeClock(), SequentialIdGenerator()
    seed = await seed_run(
        app.state.session_factory, routine, run_id=run_id, clock=clock, id_gen=ids
    )
    controller = GraphController(app.state.session_factory, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(run_id, seed.projection_position, "accept_run")
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    await controller.handle_command(
        run_id, started.projection_position, "schedule_tick", {"max_grants": 1, "lease_seconds": 60}
    )
    async with app.state.session_factory() as session:
        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
        lease = next(iter(leases_view(projection).values()))
        await request_graph_clarification(
            session,
            SignalQueue(EventSignalTransport(create_wired_event_store_v2(session))),
            run_id=run_id,
            node_id=lease.node_id,
            execution_id=lease.execution_id,
            task_id="c",
            step_id="a/b",
            attempt_num=1,
            request_id="first-owner-question",
            questions=[
                ClarificationQuestion(id="q", question="Choose a path", question_type="free_text")
            ],
            requested_at=clock.now(),
        )
        await session.commit()
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200, response.text
    tasks = {
        (task["step_id"], task["id"]): task
        for step in response.json()["steps"]
        for task in step["tasks"]
    }
    assert set(tasks) == {("a/b", "c"), ("a", "b/c")}
    assert {task["task_region_id"] for task in tasks.values()} == {
        task_region_id("a/b", "c"),
        task_region_id("a", "b/c"),
    }
    assert tasks["a/b", "c"]["pending_clarification_count"] == 1
    assert tasks["a", "b/c"]["pending_clarification_count"] == 0
    while await advance_graph_archival_maintenance_once(app):
        pass
    topology = await client.get(f"/api/runs/{run_id}/graph/topology")
    assert topology.status_code == 200, topology.text
    workers = [node for node in topology.json()["nodes"] if node.get("kind") == "worker"]
    assert len({node["task_region_id"] for node in workers}) == 2
    assert {node["task_region_id"] for node in workers} == {
        task["task_region_id"] for task in tasks.values()
    }
    pending = await client.get(
        f"/api/runs/{run_id}/tasks/c/clarifications/pending", params={"step_id": "a/b"}
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["step_id"] == "a/b"
    second = await client.get(
        f"/api/runs/{run_id}/tasks/b%2Fc/clarifications/pending", params={"step_id": "a"}
    )
    assert second.status_code == 200, second.text
    assert second.json() is None


@pytest.mark.asyncio
async def test_duplicate_owners_are_rejected_by_run_creation_api(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any], git_repo: Path
) -> None:
    client, _, _, _, _ = _shared_app_fixture
    routine = collision_routine().model_dump(mode="json")
    routine["steps"][0]["tasks"].append(routine["steps"][0]["tasks"][0].copy())
    response = await client.post(
        "/api/runs",
        json={"routine_embedded": routine, "repo_name": git_repo.name, "branch": "main"},
    )
    assert response.status_code == 422, response.text
    assert "task IDs must be unique" in response.text
    routine = RoutineConfig.model_validate_json(collision_routine().model_dump_json()).model_dump(
        mode="json"
    )
    routine["steps"].append(routine["steps"][0].copy())
    response = await client.post(
        "/api/runs",
        json={"routine_embedded": routine, "repo_name": git_repo.name, "branch": "main"},
    )
    assert response.status_code == 422, response.text
    assert "step IDs must be unique" in response.text


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_generated_node_collision_is_rejected_by_run_creation_api(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any], git_repo: Path
) -> None:
    client, _, _, _, _ = _shared_app_fixture
    routine = collision_routine().model_dump(mode="json")
    routine["steps"].append(
        {"id": "01-a", "title": "Third", "tasks": [{"id": "b-c-01", "title": "Third"}]}
    )
    response = await client.post(
        "/api/runs",
        json={"routine_embedded": routine, "repo_name": git_repo.name, "branch": "main"},
    )
    assert response.status_code == 422, response.text
    assert "duplicate graph node" in response.text
    assert "worker-01-a-b-c-01" in response.text


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_parameterized_and_dynamic_templates_validate_before_runtime_inputs(
    _shared_app_fixture: tuple[AsyncClient, Any, Path, Path, Any], git_repo: Path
) -> None:
    client, _, _, _, _ = _shared_app_fixture
    parameterized = collision_routine().model_dump(mode="json")
    parameterized["inputs"] = [{"name": "objective", "required": True}]
    parameterized["steps"][0]["tasks"][0]["task_context"] = "Implement {{ objective }}"
    dynamic = yaml.safe_load(
        (Path(__file__).parents[2] / "routines/dynamic-graph-feature/routine.yaml").read_text()
    )["routine"]
    for routine, config in [
        (parameterized, {"objective": "Build the artifact"}),
        (dynamic, {"feature_spec_path": "docs/spec.md", "acceptance_command": "true"}),
    ]:
        validate_graph_routine(RoutineConfig.model_validate(routine))
        response = await client.post(
            "/api/runs",
            json={
                "routine_embedded": routine,
                "repo_name": git_repo.name,
                "branch": "main",
                "config": config,
            },
        )
        assert response.status_code == 201, response.text
