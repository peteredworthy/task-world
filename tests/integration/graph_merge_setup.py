"""Disposable graph run setup for real Git merge API tests."""

from pathlib import Path
from typing import Any

from httpx import AsyncClient

from orchestrator.config import AgentRunnerType, RoutineConfig
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import GraphController
from orchestrator.state import create_run_from_routine
from orchestrator.workflow import WorkflowService
from tests.integration.git_helpers import _git


async def create_paused_graph_run(app: Any, client: AsyncClient, repo: Path) -> dict[str, Any]:
    """Create a paused graph run on its own real Git worktree."""
    routine = RoutineConfig.model_validate(
        {
            "id": "back-merge-graph",
            "name": "Back Merge Graph",
            "steps": [{"id": "S-01", "title": "Step", "tasks": [{"id": "T-01", "title": "Task"}]}],
        }
    )
    run = create_run_from_routine(routine, repo_name=repo.name, source_branch="main")
    run.execution_mode = "graph"
    run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
    run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
    run_id = run.id
    worktree_path = repo.parent / f"run-{run_id}"
    _git(
        ["worktree", "add", "-b", f"orchestrator/run-{run_id}", str(worktree_path), "HEAD"],
        cwd=repo,
    )
    run.worktree_path = str(worktree_path)
    async with app.state.session_factory() as session:
        await WorkflowService(session).create_run(run)
    controller = GraphController(
        app.state.session_factory, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    for command in ("accept_run", "start", "pause", "pause"):
        await controller.handle_command(run_id, await controller.current_position(run_id), command)
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "paused"
    assert data["worktree_path"] == str(worktree_path)
    return data
