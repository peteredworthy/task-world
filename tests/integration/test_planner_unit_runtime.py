"""Planner-created workers use the production builder checkpoint contract."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.api import create_app
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    PatchCommandContext,
    build_projection,
    output_record_payloads_view,
    task_units_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphRunLifecycleService,
    RunnerOwnedProcessRegistry,
    instantiate_horizon_template,
    read_graph_lifecycle_view,
    seed_run,
)
from orchestrator.runners import ExecutionContext, ExecutionResult
from orchestrator.workflow import GraphRunDriver, SignalConsumer
from tests.integration.git_helpers import _commit_file
from tests.integration.test_graph_activity_stream import (
    OutputAgent,
    _create_run,
    _create_service,
    _routine,
)
from tests.integration.test_graph_runner_e2e import (
    AgentFactory,
    FixedClock,
    SequentialIds,
    _create_repo,
    _read_events,
)

pytestmark = pytest.mark.graph_qualification

RUN = "planner-worker"
WORKER = "worker-implementation-region-new"
VERIFIER = "verifier-validation-region-new"
QUESTION = "Which audience should see the task detail?"


class StoppingBuilder(OutputAgent):
    """Stops in four different ways, each time leaving a file, and then submits."""

    def __init__(self) -> None:
        super().__init__([])
        self.files_at_start: list[list[str]] = []
        self.rejection = ""
        self.holding = asyncio.Event()

    async def execute(
        self, context: ExecutionContext, *callbacks: Any, **options: Any
    ) -> ExecutionResult:
        if context.node_id != WORKER:
            return await super().execute(context, *callbacks, **options)
        checkout = Path(context.working_dir)
        self.files_at_start.append(sorted(path.name for path in checkout.glob("turn-*.txt")))
        turn = len(self.files_at_start)
        (checkout / f"turn-{turn}.txt").write_text(f"work of turn {turn}\n")
        if turn == 1:
            (checkout / "README.md").write_text("broken\n")
            _on_checklist_update, on_submit = callbacks[:2]
            try:
                await on_submit()
            except ValueError as error:
                self.rejection = str(error)
            return ExecutionResult(success=True)
        if turn == 2:
            assert (checkout / "README.md").read_text() == "broken\n"
            (checkout / "README.md").write_text("ready again\n")
            assert context.clarification_callback is not None
            await context.clarification_callback(QUESTION)
            return ExecutionResult(success=True, completion_cause="terminal_answer_completed")
        assert QUESTION in context.prompt and "Only workspace members" in context.prompt
        if turn == 3:
            return ExecutionResult(success=True, output_lines=["Half done, out of turns."])
        if turn == 4:
            self.holding.set()
            await asyncio.Future[None]()
        return await super().execute(context, *callbacks, **options)


async def _plan_a_unit(sessions: async_sessionmaker[AsyncSession], repo: Path) -> GraphController:
    """Start a run whose planner added a unit beside the declared task."""
    routine, clock, ids = _routine(), FixedClock(), SequentialIds()
    await _create_run(sessions, routine, run_id=RUN, repo=repo)
    await seed_run(sessions, routine, run_id=RUN, clock=clock, id_gen=ids, task_units=True)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    for command in ("accept_run", "start"):
        await controller.handle_command(RUN, await controller.current_position(RUN), command, {})
    records = output_record_payloads_view(await controller.read_projection(RUN)).values()
    (requirement,) = [record for record in records if record.record_type == "requirement_record"]

    def port(name: str, schema: str) -> dict[str, Any]:
        return {"port": name, "direction": "input", "schema": schema, "required": True}

    context = [
        port("routine_snapshot", "RoutineSnapshot"),
        port("requirement_1", "RequirementRecord"),
    ]
    implementation = instantiate_horizon_template(
        "implementation_region", region_id="region-new", candidate_id="candidate-new"
    )
    validation = instantiate_horizon_template("validation_region", region_id="region-new")
    implementation["ops"][0]["node"]["inputs"] = context
    validation["ops"][0]["node"] |= {
        "inputs": [port("candidate_under_test", "ImplementationCandidate"), *context],
        "base_snapshot_selection": "candidate_under_test",
    }
    ops = [*implementation["ops"], *validation["ops"]]
    for target in (WORKER, VERIFIER):
        ops += [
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
    position = await controller.current_position(RUN)
    result = await controller.handle_command(
        RUN,
        position,
        "submit_patch",
        {"patch_id": "planner-runtime-unit", "base_graph_position": position, "ops": ops},
        context=PatchCommandContext(
            run_id=RUN,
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


async def _answer(database: Path) -> None:
    """Answer the builder's question the way the operator's browser does."""
    app = create_app(db_path=str(database))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            path = f"/api/runs/{RUN}"
            (action,) = (await client.get(f"{path}/pending-actions")).raise_for_status().json()
            detail = (await client.get(path)).raise_for_status().json()
            (task,) = [
                task
                for step in detail["steps"]
                for task in step["tasks"]
                if task["task_region_id"] == "region-new"
            ]
            assert task["status"] == "pending_user_action"
            assert task["pending_action_type"] == "clarification"
            assert task["pending_clarification_count"] == 1
            request = action["clarification_request"]
            (question,) = request["questions"]
            response = await client.post(
                f"{path}/tasks/{action['task_id']}/clarifications/{request['id']}/respond",
                json={
                    "answers": [
                        {"question_id": question["id"], "free_text": "Only workspace members"}
                    ]
                },
            )
            assert response.status_code == 200, response.text
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_a_planned_builder_keeps_its_work_and_revision_however_it_stops(
    tmp_path: Path,
) -> None:
    repo, database = tmp_path / "repo", tmp_path / "planner-runtime.db"
    _create_repo(repo)
    (repo / ".task-world").mkdir()
    _commit_file(repo, "README.md", "ready\n", "satisfy the gate")
    _commit_file(
        repo, ".task-world/config.yaml", 'test_command: "grep -q ready README.md"\n', "add a gate"
    )
    engine = create_engine(database)
    await init_db(engine)
    sessions = create_session_factory(engine)
    controller = await _plan_a_unit(sessions, repo)
    worker, registry = StoppingBuilder(), RunnerOwnedProcessRegistry()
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

    async def paused_for(reason: str) -> None:
        async with sessions() as session:
            view = await read_graph_lifecycle_view(session, RUN)
        assert (view.status, view.pause_reason) == ("paused", reason)

    try:
        # Turn 1 fails the submission gate. Turn 2 asks a question.
        await driver.run(RUN)
        await consumer._process_run(RUN)
        await paused_for("awaiting_user_input")
        await _answer(database)
        await consumer._process_run(RUN)

        # Turn 3 returns without submitting. The operator pauses turn 4.
        running = asyncio.create_task(driver.run(RUN))
        try:
            await asyncio.wait_for(worker.holding.wait(), timeout=20)
            async with sessions() as session:
                await GraphRunLifecycleService(session).pause_run(RUN)
            await consumer._process_run(RUN)
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        await paused_for("manual_pause")
        async with sessions() as session:
            await GraphRunLifecycleService(session).resume_run(RUN)
        await consumer._process_run(RUN)

        # Turn 5 submits.
        await driver.run(RUN)
        events = await _read_events(sessions, RUN)
        unit = task_units_view(await controller.read_projection(RUN))["region-new"].unit
    finally:
        await engine.dispose()

    assert '"rejection_category":"candidate_check_failed"' in worker.rejection
    turns = [f"turn-{turn}.txt" for turn in range(1, 6)]
    assert worker.files_at_start == [turns[:count] for count in range(5)]
    assert all((repo / name).is_file() for name in turns)
    checkpoints = [e.payload for e in events if e.event_type == "task_builder_checkpointed"]
    assert [(c["node_id"], c["reason"], c["revision"]) for c in checkpoints] == [
        (WORKER, "local_repair", 1),
        (WORKER, "awaiting_user_input", 1),
        (WORKER, "clean_exit", 1),
        (WORKER, "operator_pause", 1),
    ]
    bases = [
        e.payload["base_snapshot_id"]
        for e in events
        if e.event_type == "lease_granted" and e.payload["node_id"] == WORKER
    ]
    assert bases[1:] == [c["snapshot_id"] for c in checkpoints]
    (candidate,) = [
        e
        for e in events
        if e.event_type == "output_record_accepted"
        and e.payload.get("producer_node_id") == WORKER
        and e.payload.get("record_type") == "candidate"
    ]
    assert candidate.position > max(
        e.position for e in events if e.event_type == "task_builder_checkpointed"
    )
    assert (unit.status, unit.revision, unit.accepted_candidate_id) == (
        "closed",
        1,
        "candidate-new-1",
    )
    assert not any(e.event_type == "task_revision_opened" for e in events)
    assert task_units_view(build_projection(events))["region-new"].unit == unit
