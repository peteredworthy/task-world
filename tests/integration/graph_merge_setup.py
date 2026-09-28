"""Disposable graph run setup for real Git merge API tests."""

from pathlib import Path
from typing import Any

from httpx import AsyncClient

from orchestrator.config import AgentRunnerType, RoutineConfig
from orchestrator.db import commit_with_event_outbox, create_wired_event_store_v2
from orchestrator.graph import FakeClock, SequentialIdGenerator
from orchestrator.graph_runtime import GraphController
from orchestrator.state import create_run_from_routine
from orchestrator.workflow import (
    PersistentEventEmitter,
    RunWorktreeCommitCompleted,
    WorkflowService,
)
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
    return await _create_graph_run(
        app,
        client,
        repo,
        routine,
        commands=("accept_run", "start", "pause", "pause"),
        status="paused",
    )


async def create_active_empty_graph_run(
    app: Any, client: AsyncClient, repo: Path
) -> dict[str, Any]:
    """Create an active graph run with no task nodes for merge-receipt tests."""
    routine = RoutineConfig.model_validate(
        {"id": "merge-receipt-graph", "name": "Merge Receipt Graph", "steps": []}
    )
    return await _create_graph_run(
        app, client, repo, routine, commands=("accept_run", "start"), status="active"
    )


async def _create_graph_run(
    app: Any,
    client: AsyncClient,
    repo: Path,
    routine: RoutineConfig,
    *,
    commands: tuple[str, ...],
    status: str,
) -> dict[str, Any]:
    """Persist a graph run and advance its lifecycle in a real worktree."""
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
    for command in commands:
        await controller.handle_command(run_id, await controller.current_position(run_id), command)
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == status
    assert data["worktree_path"] == str(worktree_path)
    return data


async def complete_graph_run(app: Any, client: AsyncClient, run_id: str) -> None:
    """Complete the empty graph, leaving finalization receipt pending."""
    controller = GraphController(
        app.state.session_factory, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    await controller.handle_command(run_id, await controller.current_position(run_id), "complete")
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "finalizing"


async def finalize_graph_run(app: Any, client: AsyncClient, run_id: str, worktree: Path) -> None:
    """Record the accepted worktree tree through the normal finalization event."""
    accepted_tree_sha = _git(["rev-parse", "HEAD^{tree}"], cwd=worktree)
    async with app.state.session_factory() as session:
        emitter = PersistentEventEmitter(create_wired_event_store_v2(session))
        await emitter.emit(
            RunWorktreeCommitCompleted(
                run_id=run_id,
                task_id="__run_finalization__",
                worktree_path=str(worktree),
                commit_type="graph_run_finalization",
                message="Finalize graph merge fixture",
                created_commit=False,
                accepted_tree_sha=accepted_tree_sha,
            )
        )
        await commit_with_event_outbox(session)
    response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"
