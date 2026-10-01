"""Agent CRUD and settings retain meaning through saved routines and dispatch."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RoutineConfig
from orchestrator.db import init_db
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    StaticGraphAgentFactory,
    assemble_graph_dispatch_context,
    seed_run,
)
from orchestrator.runners import AgentNotFoundError, create_agent_runner, seed_default_agents

pytestmark = pytest.mark.graph_qualification


async def test_saved_agent_id_survives_rename_and_resolves_task_profile(
    tmp_path: Path,
) -> None:
    task_profile = "designer"
    defaults = {"designer": "task-model", "architect": "agent-model"}
    fallback = "base"
    expected = "task-model"
    app = create_app(db_path=tmp_path / "agents.db", routine_dirs=[])
    await init_db(app.state.engine)
    sessions = app.state.session_factory
    async with sessions() as session:
        await seed_default_agents(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        created = await api.post(
            "/api/agents",
            json={
                "name": "Original label",
                "system_prompt": "Retain this exact instruction.",
                "model_profile": "architect",
            },
        )
        assert created.status_code == 201
        agent_id = created.json()["id"]
        for runner_type, values in [
            ("codex_server", defaults),
            ("cli_subprocess", {"designer": "wrong-runner", "architect": "wrong-runner"}),
        ]:
            configured = await api.put(
                f"/api/agent-runners/{runner_type}/model-profile-defaults",
                json={
                    "agent_runner_type": runner_type,
                    "model_profile_defaults": values,
                },
            )
            assert configured.status_code == 200
        saved = tmp_path / "routine.yaml"
        saved.write_text(
            yaml.safe_dump(
                {
                    "id": "stable-agent",
                    "name": "Stable agent",
                    "builder_agent": agent_id,
                    "steps": [
                        {
                            "id": "step",
                            "title": "Step",
                            "tasks": [
                                {
                                    "id": "task",
                                    "title": "Task",
                                    "profile": task_profile,
                                    "task_context": "Perform the requested task.",
                                    "requirements": [{"id": "R1", "desc": "Done"}],
                                }
                            ],
                        }
                    ],
                }
            )
        )
        routine = RoutineConfig.model_validate(yaml.safe_load(saved.read_text()))
        clock, ids = FakeClock(), SequentialIdGenerator()
        await seed_run(sessions, routine, run_id="run", clock=clock, id_gen=ids)
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        accepted = await controller.handle_command(
            "run", await controller.current_position("run"), "accept_run"
        )
        started = await controller.handle_command("run", accepted.projection_position, "start")
        scheduled = await controller.handle_command(
            "run",
            started.projection_position,
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1},
        )
        item = next(item for item in scheduled.outbox_items if item.kind == "agent_dispatch")
        before = await assemble_graph_dispatch_context(sessions, item, worktree_path=str(tmp_path))
        renamed = await api.put(f"/api/agents/{agent_id}", json={"name": "Renamed label"})
        assert renamed.status_code == 200
        assert renamed.json()["id"] == agent_id
        after = await assemble_graph_dispatch_context(sessions, item, worktree_path=str(tmp_path))
        assert (
            before.agent_system_prompt
            == after.agent_system_prompt
            == "Retain this exact instruction."
        )
        assert after.node_payload["builder_agent"] == agent_id
        observed: list[tuple[AgentRunnerType, dict[str, Any]]] = []

        def build(
            agent_runner_type: AgentRunnerType,
            agent_runner_config: dict[str, Any],
            *,
            run_id: str,
            phase: str,
        ):
            observed.append((agent_runner_type, agent_runner_config))
            return create_agent_runner(
                agent_runner_type, agent_runner_config, run_id=run_id, phase=phase
            )

        factory = StaticGraphAgentFactory(
            AgentRunnerType.CODEX_SERVER,
            {"model": fallback} if fallback else {},
            runner_builder=build,
        )
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            factory,
            worktree_path=tmp_path,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        assert executor._execution_context(after).prompt.startswith(
            "Retain this exact instruction."
        )
        factory.create_runner(after)
        assert observed == [(AgentRunnerType.CODEX_SERVER, {"model": expected} if expected else {})]
        deleted = await api.delete(f"/api/agents/{agent_id}")
        assert deleted.status_code == 204
        with pytest.raises(AgentNotFoundError, match=agent_id):
            await assemble_graph_dispatch_context(sessions, item, worktree_path=str(tmp_path))
    await app.state.engine.dispose()


async def test_default_identity_survives_rename_and_reseeding(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "defaults.db", routine_dirs=[])
    await init_db(app.state.engine)
    async with app.state.session_factory() as session:
        await seed_default_agents(session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        original = (await api.get("/api/agents")).json()
        builder = next(agent for agent in original if agent["name"] == "Builder")
        assert builder["id"] == "default-builder"
        renamed = await api.put(f"/api/agents/{builder['id']}", json={"name": "Renamed default"})
        assert renamed.status_code == 200
        reused_label = await api.post(
            "/api/agents", json={"name": "Builder", "system_prompt": "A different Agent."}
        )
        assert reused_label.status_code == 201
        async with app.state.session_factory() as session:
            await seed_default_agents(session)
        agents = (await api.get("/api/agents")).json()
        assert len(agents) == 4
        assert (
            next(agent for agent in agents if agent["id"] == builder["id"])["name"]
            == "Renamed default"
        )
        assert (await api.delete(f"/api/agents/{builder['id']}")).status_code == 204
        await seed_run(
            app.state.session_factory,
            RoutineConfig.model_validate(
                {
                    "id": "reseed",
                    "name": "Reseed",
                    "steps": [
                        {"id": "s", "title": "Step", "tasks": [{"id": "t", "title": "Task"}]}
                    ],
                }
            ),
            run_id="reseed-run",
            clock=FakeClock(),
            id_gen=SequentialIdGenerator(),
        )
        restored = (await api.get(f"/api/agents/{builder['id']}")).json()
        assert restored["id"] == "default-builder"
        assert restored["name"] == "Builder (default-builder)"
        custom = (await api.get(f"/api/agents/{reused_label.json()['id']}")).json()
        assert custom["name"] == "Builder"
        assert custom["system_prompt"] == "A different Agent."
    await app.state.engine.dispose()
