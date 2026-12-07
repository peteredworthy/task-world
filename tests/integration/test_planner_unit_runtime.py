"""Planner-created workers use the production builder checkpoint contract."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.api import create_app
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    PatchCommandContext,
    accepted_output_records_by_node_port_view,
    build_projection,
    node_states_view,
    output_record_payloads_view,
    task_units_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphRunLifecycleService,
    OutboxDispatcher,
    RunnerOwnedProcessRegistry,
    instantiate_horizon_template,
    read_graph_lifecycle_view,
    seed_run,
)
from orchestrator.workflow import GraphRunDriver, SignalConsumer
from tests.integration.test_graph_activity_stream import (
    ClarificationAgent,
    OutputAgent,
    PausedBuilderAgent,
    _create_run,
    _create_service,
    _routine,
)
from tests.integration.test_graph_runner_e2e import (
    AgentFactory,
    FixedClock,
    RejectedSubmitThenReturnAgent,
    ScriptedUnitWorkerAgent,
    SequentialIds,
    SequencedGradingAgent,
    _copy_repo,
    _create_repo,
    _read_events,
    _schedule_dispatch_and_wait,
    _seed_active_run,
)

pytestmark = [pytest.mark.graph_qualification, pytest.mark.xdist_group("planner_unit_runtime")]


@pytest.fixture
async def file_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    engine = create_engine(tmp_path / "planner-runtime.db")
    await init_db(engine)
    yield engine, create_session_factory(engine)
    await engine.dispose()


@pytest.fixture(scope="module")
def runner_repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = tmp_path_factory.mktemp("planner-runtime-repo") / "repo"
    _create_repo(repo)
    return repo


@pytest.mark.asyncio
async def test_planner_worker_checkpoint_continues_without_spending_a_review_revision(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "planner-worker-checkpoint"
    _copy_repo(runner_repo_template, repo)
    clock, ids = FixedClock(), SequentialIds()
    run_id = "planner-worker-checkpoint"
    controller = await _seed_active_run(sessions, run_id, clock, ids, task_units=True)
    dynamic_worker = "worker-implementation-region-new"
    worker = ScriptedUnitWorkerAgent(
        {"worker-step-1-task-1": ["submit"], dynamic_worker: ["exit", "stall", "stall", "submit"]}
    )
    verifier = SequencedGradingAgent(["A", "A"])
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": worker, "verifier": verifier}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)

    projection = await controller.read_projection(run_id)
    requirement = next(
        record
        for record in output_record_payloads_view(projection).values()
        if record.record_type == "requirement_record" and record.value.id == "req-1"
    )
    implementation = instantiate_horizon_template(
        "implementation_region", region_id="region-new", candidate_id="candidate-new"
    )
    validation = instantiate_horizon_template("validation_region", region_id="region-new")
    context_inputs = [
        {
            "port": "routine_snapshot",
            "direction": "input",
            "schema": "RoutineSnapshot",
            "required": True,
        },
        {
            "port": "requirement_1",
            "direction": "input",
            "schema": "RequirementRecord",
            "required": True,
        },
    ]
    implementation["ops"][0]["node"]["inputs"] = context_inputs
    validation["ops"][0]["node"]["inputs"] = [
        {
            "port": "candidate_under_test",
            "direction": "input",
            "schema": "ImplementationCandidate",
            "required": True,
        },
        *context_inputs,
    ]
    validation["ops"][0]["node"]["base_snapshot_selection"] = "candidate_under_test"
    ops = [*implementation["ops"], *validation["ops"]]
    for target in (dynamic_worker, "verifier-validation-region-new"):
        ops.append(
            {
                "op": "create_edge",
                "edge_id": f"requirement-{target}",
                "from_node_id": requirement.producer_node_id,
                "from_port": "requirement",
                "to_node_id": target,
                "to_port": "requirement_1",
            }
        )
        ops.append(
            {
                "op": "create_edge",
                "edge_id": f"snapshot-{target}",
                "from_node_id": "routine-snapshot",
                "from_port": "snapshot",
                "to_node_id": target,
                "to_port": "routine_snapshot",
                "accepted_record_selector": {
                    "record_type": "routine_snapshot",
                    "schema": "RoutineSnapshot",
                },
            }
        )
    position = await controller.current_position(run_id)
    accepted = await controller.handle_command(
        run_id,
        position,
        "submit_patch",
        {"patch_id": "dynamic-checkpoint", "base_graph_position": position, "ops": ops},
        context=PatchCommandContext(
            run_id=run_id,
            current_graph_position=position,
            proposed_by_node_id="planner-test",
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
    )
    assert accepted.events[0].event_type == "graph_patch_accepted", accepted.events
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    events = await _read_events(sessions, run_id)
    checkpoints = [
        event
        for event in events
        if event.event_type == "task_builder_checkpointed"
        and event.payload["node_id"] == dynamic_worker
    ]
    assert checkpoints, [
        (event.event_type, event.payload.get("node_id"), event.payload.get("reason"))
        for event in events
        if event.payload.get("node_id") == dynamic_worker and event.event_type != "node_created"
    ]
    checkpoint = checkpoints[0]
    assert checkpoint.payload["revision"] == 1
    assert (
        task_units_view(await controller.read_projection(run_id))["region-new"].unit.revision == 1
    )
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    projection = await controller.read_projection(run_id)
    assert node_states_view(projection)[dynamic_worker] == "planned"
    assert not accepted_output_records_by_node_port_view(projection).get(dynamic_worker)
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    projection = await controller.read_projection(run_id)
    assert node_states_view(projection)[dynamic_worker] == "suspended"
    assert not accepted_output_records_by_node_port_view(projection).get(dynamic_worker)
    for command in ("pause", "pause", "resume", "resume"):
        await controller.handle_command(run_id, await controller.current_position(run_id), command)
    for _ in range(5):
        await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    projection = await controller.read_projection(run_id)
    unit = task_units_view(projection)["region-new"].unit
    assert (unit.status, unit.revision, unit.accepted_candidate_id) == (
        "closed",
        1,
        "candidate-new-1",
    )
    assert worker.files_at_start[dynamic_worker][0] == []
    assert worker.files_at_start[dynamic_worker][-1] == [f"{dynamic_worker}-attempt-1.txt"]
    events = await _read_events(sessions, run_id)
    assert [
        (saved.revision, saved.changed_path_count, saved.paused)
        for saved in unit.builder_checkpoints
    ] == [(1, 1, False), (1, 0, False), (1, 0, True)]
    continuation_bases = [
        event.payload["base_snapshot_id"]
        for event in events
        if event.event_type == "lease_granted" and event.payload["node_id"] == dynamic_worker
    ][1:]
    assert continuation_bases == [saved.snapshot_id for saved in unit.builder_checkpoints]
    assert not any(
        event.event_type == "task_revision_opened" and event.payload.get("unit_id") == "region-new"
        for event in events
    )
    assert task_units_view(build_projection(events))["region-new"].unit == unit


@pytest.mark.asyncio
async def test_planner_worker_clarification_resumes_its_checkpoint(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    engine, sessions = file_db
    repo = tmp_path / "planner-worker-clarification"
    _copy_repo(runner_repo_template, repo)
    run_id = "planner-worker-clarification"
    controller = await _seed_planner_unit_for_driver(sessions, run_id, repo)
    worker = ClarificationAgent()
    registry = RunnerOwnedProcessRegistry()
    driver = _planner_driver(
        sessions, repo, {"worker": worker, "verifier": OutputAgent([], grade="A")}, registry
    )
    await driver.run(run_id)

    async def idle_graph_runner(_run_id: str) -> None:
        return

    consumer = SignalConsumer(sessions, _create_service, graph_runner=idle_graph_runner)
    await consumer._process_run(run_id)
    async with sessions() as session:
        paused = await read_graph_lifecycle_view(session, run_id)
        assert paused.status == "paused" and paused.pause_reason == "awaiting_user_input"

    assert engine.url.database is not None
    app = create_app(db_path=engine.url.database)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            pending = await client.get(f"/api/runs/{run_id}/pending-actions")
            assert pending.status_code == 200
            actions = pending.json()
            assert len(actions) == 1
            task_id = actions[0]["task_id"]
            request = actions[0]["clarification_request"]
            detail = await client.get(f"/api/runs/{run_id}")
            assert detail.status_code == 200, detail.text
            (task,) = [
                task
                for step in detail.json()["steps"]
                for task in step["tasks"]
                if task["task_region_id"] == "region-new"
            ]
            assert task["status"] == "pending_user_action"
            assert task["pending_action_type"] == "clarification"
            assert task["pending_clarification_count"] == 1
            question = request["questions"][0]
            response = await client.post(
                f"/api/runs/{run_id}/tasks/{task_id}/clarifications/{request['id']}/respond",
                json={
                    "answers": [
                        {"question_id": question["id"], "free_text": "Only workspace members"}
                    ]
                },
            )
            assert response.status_code == 200, response.text
    finally:
        await app.state.engine.dispose()
    await consumer._process_run(run_id)
    await driver.run(run_id)

    events = await _read_events(sessions, run_id)
    checkpoints = [e for e in events if e.event_type == "task_builder_checkpointed"]
    assert [
        (e.payload["node_id"], e.payload["reason"], e.payload["revision"]) for e in checkpoints
    ] == [("worker-implementation-region-new", "awaiting_user_input", 1)]
    assert (repo / "clarification-draft.txt").read_text() == "rough draft\n"
    unit = task_units_view(await controller.read_projection(run_id))["region-new"].unit
    assert (unit.status, unit.revision) == ("closed", 1)
    assert not any(e.event_type == "task_revision_opened" for e in events)
    assert task_units_view(build_projection(events))["region-new"].unit == unit


async def _seed_planner_unit_for_driver(
    sessions: async_sessionmaker[AsyncSession], run_id: str, repo: Path
) -> GraphController:
    routine = _routine()
    await _create_run(sessions, routine, run_id=run_id, repo=repo)
    clock, ids = FixedClock(), SequentialIds()
    await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids, task_units=True)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    position = await controller.current_position(run_id)
    accepted = await controller.handle_command(run_id, position, "accept_run", {})
    await controller.handle_command(run_id, accepted.projection_position, "start", {})
    initial_worker = ScriptedUnitWorkerAgent({"worker-step-1-task-1": ["submit"]})
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": initial_worker, "verifier": SequencedGradingAgent(["A"])}),
        worktree_path=repo,
        artifact_store=FilesystemArtifactStore(repo.parent / "initial-artifacts"),
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    await _schedule_dispatch_and_wait(controller, dispatcher, executor, run_id)
    projection = await controller.read_projection(run_id)
    requirement = next(
        record
        for record in output_record_payloads_view(projection).values()
        if record.record_type == "requirement_record" and record.value.id == "req-1"
    )
    implementation = instantiate_horizon_template(
        "implementation_region", region_id="region-new", candidate_id="candidate-new"
    )
    validation = instantiate_horizon_template("validation_region", region_id="region-new")
    context_inputs = [
        {
            "port": "routine_snapshot",
            "direction": "input",
            "schema": "RoutineSnapshot",
            "required": True,
        },
        {
            "port": "requirement_1",
            "direction": "input",
            "schema": "RequirementRecord",
            "required": True,
        },
    ]
    implementation["ops"][0]["node"]["inputs"] = context_inputs
    validation["ops"][0]["node"]["inputs"] = [
        {
            "port": "candidate_under_test",
            "direction": "input",
            "schema": "ImplementationCandidate",
            "required": True,
        },
        *context_inputs,
    ]
    validation["ops"][0]["node"]["base_snapshot_selection"] = "candidate_under_test"
    dynamic_worker = "worker-implementation-region-new"
    dynamic_verifier = "verifier-validation-region-new"
    ops = [*implementation["ops"], *validation["ops"]]
    for target in (dynamic_worker, dynamic_verifier):
        ops.extend(
            [
                {
                    "op": "create_edge",
                    "edge_id": f"requirement-{target}",
                    "from_node_id": requirement.producer_node_id,
                    "from_port": "requirement",
                    "to_node_id": target,
                    "to_port": "requirement_1",
                },
                {
                    "op": "create_edge",
                    "edge_id": f"snapshot-{target}",
                    "from_node_id": "routine-snapshot",
                    "from_port": "snapshot",
                    "to_node_id": target,
                    "to_port": "routine_snapshot",
                    "accepted_record_selector": {
                        "record_type": "routine_snapshot",
                        "schema": "RoutineSnapshot",
                    },
                },
            ]
        )
    position = await controller.current_position(run_id)
    result = await controller.handle_command(
        run_id,
        position,
        "submit_patch",
        {"patch_id": "planner-runtime-unit", "base_graph_position": position, "ops": ops},
        context=PatchCommandContext(
            run_id=run_id,
            current_graph_position=position,
            proposed_by_node_id="planner-test",
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
    )
    assert result.events[0].event_type == "graph_patch_accepted", str(result.events[0].payload)
    return controller


def _planner_driver(
    sessions: async_sessionmaker[AsyncSession],
    repo: Path,
    agents: dict[str, Any],
    registry: RunnerOwnedProcessRegistry,
) -> GraphRunDriver:
    def runtime_builder(
        session_factory: async_sessionmaker[AsyncSession],
        clock: Any,
        id_gen: Any,
        *,
        worktree_path: str | Path,
        runner_type: Any,
        runner_config: dict[str, Any] | None = None,
        artifact_store: Any,
        on_agent_output: Any = None,
        process_registry: RunnerOwnedProcessRegistry | None = None,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del worktree_path, runner_type, runner_config
        controller = GraphController(session_factory, clock, id_gen, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            session_factory,
            controller,
            AgentFactory(agents),
            worktree_path=repo,
            artifact_store=artifact_store,
            on_agent_output=on_agent_output,
            process_registry=process_registry,
        )
        return controller, executor

    return GraphRunDriver(
        sessions,
        _create_service,
        clock=FixedClock(),
        id_gen=SequentialIds(start=10_000),
        runtime_builder=runtime_builder,
        process_registry=registry,
    )


@pytest.mark.asyncio
async def test_planner_worker_operator_pause_resumes_its_checkpoint(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "planner-worker-operator-pause"
    _copy_repo(runner_repo_template, repo)
    run_id = "planner-worker-operator-pause"
    controller = await _seed_planner_unit_for_driver(sessions, run_id, repo)
    worker = PausedBuilderAgent()
    registry = RunnerOwnedProcessRegistry()
    driver = _planner_driver(
        sessions, repo, {"worker": worker, "verifier": OutputAgent([], grade="A")}, registry
    )

    async def idle_graph_runner(_run_id: str) -> None:
        return

    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_runner=idle_graph_runner,
        graph_execution_quiescence_preparer=registry.prepare_run_quiescence,
        graph_execution_quiescer=registry.quiesce_run,
        graph_safe_effect_drainer=driver.quiesce_run,
        graph_owner_checker=registry.has_run_owners,
    )
    running = asyncio.create_task(driver.run(run_id))
    try:
        await asyncio.wait_for(worker.started.wait(), timeout=10)
        async with sessions() as session:
            await GraphRunLifecycleService(session).pause_run(run_id)
        await consumer._process_run(run_id)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    assert (repo / "paused-draft.txt").read_text() == "work before pause\n"
    async with sessions() as session:
        paused = await read_graph_lifecycle_view(session, run_id)
        assert paused.status == "paused" and paused.pause_reason == "manual_pause"
        await GraphRunLifecycleService(session).resume_run(run_id)
    await consumer._process_run(run_id)
    await driver.run(run_id)
    events = await _read_events(sessions, run_id)
    checkpoints = [e for e in events if e.event_type == "task_builder_checkpointed"]
    assert [
        (e.payload["node_id"], e.payload["reason"], e.payload["revision"]) for e in checkpoints
    ] == [("worker-implementation-region-new", "operator_pause", 1)]
    unit = task_units_view(await controller.read_projection(run_id))["region-new"].unit
    assert (unit.status, unit.revision) == ("closed", 1)
    assert not any(e.event_type == "task_revision_opened" for e in events)
    assert task_units_view(build_projection(events))["region-new"].unit == unit


@pytest.mark.asyncio
async def test_planner_worker_local_repair_keeps_revision(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
    runner_repo_template: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "planner-local-repair"
    _copy_repo(runner_repo_template, repo)
    (repo / "README.md").write_text("ready\n")
    (repo / ".task-world").mkdir()
    (repo / ".task-world/config.yaml").write_text('test_command: "grep -q ready README.md"\n')
    subprocess.run(["git", "add", "README.md", ".task-world/config.yaml"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "configure gate",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    run_id = "planner-local-repair"
    controller = await _seed_planner_unit_for_driver(sessions, run_id, repo)
    worker = RejectedSubmitThenReturnAgent()
    driver = _planner_driver(
        sessions,
        repo,
        {"worker": worker, "verifier": OutputAgent([], grade="A")},
        RunnerOwnedProcessRegistry(),
    )
    await driver.run(run_id)
    events = await _read_events(sessions, run_id)
    assert worker.rejection and '"rejection_category":"candidate_check_failed"' in worker.rejection
    assert worker.initial_readmes == ["ready\n", "candidate is broken\n"]
    checkpoints = [
        e
        for e in events
        if e.event_type == "task_builder_checkpointed"
        and e.payload["node_id"] == "worker-implementation-region-new"
    ]
    assert [(e.payload["reason"], e.payload["revision"]) for e in checkpoints] == [
        ("local_repair", 1)
    ]
    candidates = [
        e
        for e in events
        if e.event_type == "output_record_accepted"
        and e.payload.get("producer_node_id") == "worker-implementation-region-new"
        and e.payload.get("record_type") == "candidate"
    ]
    assert len(candidates) == 1 and candidates[0].position > checkpoints[0].position
    assert not any(
        e.event_type == "task_revision_opened" and e.payload.get("unit_id") == "region-new"
        for e in events
    )
    unit = task_units_view(await controller.read_projection(run_id))["region-new"].unit
    assert (unit.status, unit.revision) == ("closed", 1)
    assert task_units_view(build_projection(events))["region-new"].unit == unit
