"""Configured Agent instructions survive the real graph dispatch boundary."""

from datetime import UTC, datetime
from pathlib import Path

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RoutineConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    StaticGraphAgentFactory,
    assemble_graph_dispatch_context,
    seed_run,
)
from orchestrator.runners import AgentConfigModel


async def test_graph_worker_dispatch_uses_named_agent_prompt(tmp_path: Path) -> None:
    engine = create_engine(tmp_path / "graph-agent-prompt.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    now = datetime(2026, 9, 24, tzinfo=UTC)
    async with sessions() as session:
        session.add(
            AgentConfigModel(
                id="custom-builder",
                name="CustomBuilder",
                system_prompt="Follow the configured custom builder discipline.",
                default_prompt="Follow the configured custom builder discipline.",
                model_profile="coder",
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    routine = RoutineConfig.model_validate(
        {
            "id": "graph-agent-prompt",
            "name": "Graph Agent prompt",
            "builder_agent": "CustomBuilder",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task",
                            "task_context": "Write the requested artifact.",
                            "requirements": [{"id": "R1", "desc": "Artifact exists"}],
                        }
                    ],
                }
            ],
        }
    )
    clock = FakeClock()
    ids = SequentialIdGenerator()
    run_id = "graph-agent-prompt-run"
    await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(
        run_id, await controller.current_position(run_id), "accept_run"
    )
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    scheduled = await controller.handle_command(
        run_id, started.projection_position, "schedule_tick", {"lease_seconds": 60, "max_grants": 1}
    )
    item = next(item for item in scheduled.outbox_items if item.kind == "agent_dispatch")
    context = await assemble_graph_dispatch_context(sessions, item, worktree_path=str(tmp_path))
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER),
        worktree_path=tmp_path,
        artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
    )

    prompt = executor._execution_context(context).prompt

    assert prompt.startswith("Follow the configured custom builder discipline.")
    assert "Write the requested artifact." in prompt
    await engine.dispose()
