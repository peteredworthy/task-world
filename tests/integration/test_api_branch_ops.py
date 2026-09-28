"""Integration tests for branch status and merge API endpoints."""

import shutil
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api.app import create_app
from orchestrator.config import RoutineSource
from orchestrator.db import init_db
from orchestrator.workflow import InMemorySignalTransport

from tests.integration.git_helpers import _commit_file, _git
from tests.integration.graph_merge_setup import create_paused_graph_run
from tests.integration.signal_helpers import DrainFn, make_drain_fn

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


# Module-level counter for unique repo names
_repo_counter = 0


@pytest.fixture
async def _shared_app_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncGenerator[tuple[AsyncClient, DrainFn, Path, Path, Any], None]:
    """A fresh FastAPI app + in-memory DB per test, built from cached routes.

    See ``tests/integration/conftest.py`` for the isolation model.
    """
    from orchestrator.config.global_config import GlobalConfig, PathsConfig

    base = tmp_path_factory.mktemp("branch_ops_shared")
    repos_dir = base / "repos"
    worktrees_dir = base / "worktrees"
    repos_dir.mkdir()
    worktrees_dir.mkdir()

    global_config = GlobalConfig(
        paths=PathsConfig(
            repos_dir=str(repos_dir),
            worktrees_dir=str(worktrees_dir),
        )
    )
    signal_transport = InMemorySignalTransport()
    app = create_app(
        db_path=":memory:",
        routine_dirs=[(FIXTURES, RoutineSource.LOCAL)],
        global_config=global_config,
    )
    app.state.signal_transport = signal_transport
    await init_db(app.state.engine)
    drain = make_drain_fn(app, signal_transport)
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, drain, repos_dir, worktrees_dir, app
    await app.state.engine.dispose()


@pytest.fixture
def git_repo(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    _base_repo: Path,
) -> Path:
    """Copy the base repo to get a uniquely-named git repo in the shared repos_dir."""
    global _repo_counter
    _repo_counter += 1
    _, _, repos_dir, _, _ = _shared_app_fixture
    repo = repos_dir / f"project_{_repo_counter}"
    shutil.copytree(str(_base_repo), str(repo))
    return repo


@pytest.fixture
async def client_with_repo(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    git_repo: Path,
) -> AsyncGenerator[tuple[AsyncClient, Path, DrainFn], None]:
    """Yield (client, git_repo, drain) using the shared app."""
    client, drain, _, _, _ = _shared_app_fixture
    yield client, git_repo, drain


async def _create_and_start_run(
    client: AsyncClient, project_path: Path, drain: DrainFn
) -> dict[str, Any]:
    """Helper: create and start a run pointing at a real git repo."""
    resp = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "agent_runner_type": "cli_subprocess",
            "routine_id": "simple-routine",
            "repo_name": project_path.name,  # Use just the repo name, not the full path
            "branch": "main",
        },
    )
    assert resp.status_code == 201
    run_id = resp.json()["id"]

    start_resp = await client.post(f"/api/runs/{run_id}/start")
    assert start_resp.status_code == 202
    await drain(run_id)
    data = (await client.get(f"/api/runs/{run_id}")).json()
    assert data["status"] == "active"
    assert data["worktree_path"] is not None
    return data


async def test_branch_status_no_divergence(
    client_with_repo: tuple[AsyncClient, Path, DrainFn],
) -> None:
    client, repo, drain = client_with_repo
    run_data = await _create_and_start_run(client, repo, drain)
    run_id = run_data["id"]

    resp = await client.get(f"/api/runs/{run_id}/branch-status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["behind_count"] == 0
    assert data["ahead_count"] == 0
    assert data["can_merge_cleanly"] is True
    assert data["has_conflicts"] is False
    assert data["source_branch"] == "main"


async def test_branch_status_behind(
    client_with_repo: tuple[AsyncClient, Path, DrainFn],
) -> None:
    client, repo, drain = client_with_repo
    run_data = await _create_and_start_run(client, repo, drain)
    run_id = run_data["id"]

    # Add a commit on main
    _git(["checkout", "main"], cwd=repo)
    _commit_file(repo, "hotfix.py", "# hotfix", "Add hotfix")
    # Switch back so worktree stays valid
    _git(["checkout", "-"], cwd=repo)

    resp = await client.get(f"/api/runs/{run_id}/branch-status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["behind_count"] == 1
    assert data["ahead_count"] == 0


async def test_graph_back_merge_from_paused_run(
    client_with_repo: tuple[AsyncClient, Path, DrainFn],
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client, repo, _ = client_with_repo
    app = _shared_app_fixture[4]
    run = await create_paused_graph_run(app, client, repo)
    run_id = run["id"]
    worktree_path = Path(run["worktree_path"])

    _commit_file(repo, "graph-hotfix.py", "# hotfix", "Add graph hotfix")
    merged = await client.post(f"/api/runs/{run_id}/back-merge")
    assert merged.status_code == 200, merged.text
    assert merged.json()["status"] == "clean"
    assert merged.json()["merge_commit"]
    assert "main" in merged.json()["message"]
    assert (worktree_path / "graph-hotfix.py").exists()


async def test_graph_back_merge_requires_paused_run(
    client_with_repo: tuple[AsyncClient, Path, DrainFn],
) -> None:
    """Back-merge should reject a graph run that has not started."""
    client, repo, _ = client_with_repo

    # Create run but don't start it (stays DRAFT)
    resp = await client.post(
        "/api/runs",
        json={
            "execution_mode": "graph",
            "agent_runner_type": "cli_subprocess",
            "routine_id": "simple-routine",
            "repo_name": str(repo),
            "branch": "main",
        },
    )
    run_id = resp.json()["id"]

    resp = await client.post(f"/api/runs/{run_id}/back-merge")
    assert resp.status_code == 409


async def test_branch_status_no_worktree(
    client_with_repo: tuple[AsyncClient, Path, DrainFn],
) -> None:
    """Branch status should fail when run has no worktree."""
    client, _repo, drain = client_with_repo

    resp = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "agent_runner_type": "cli_subprocess",
            "routine_id": "simple-routine",
            "repo_name": "not-a-git-repo",
            "branch": "main",
        },
    )
    run_id = resp.json()["id"]

    resp = await client.get(f"/api/runs/{run_id}/branch-status")
    assert resp.status_code == 400
