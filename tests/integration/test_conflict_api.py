"""Integration tests for conflict detection, resolution, and revert API endpoints.

Tests cover:
- Auto-commit on clean back-merge
- Conflict file listing via GET /review/conflicts
- Per-block conflict resolution via POST /review/conflicts/{path}/resolve
- Revert of a back-merge via POST /review/revert-back-merge

Each test gets its own FastAPI app and in-memory database; ``create_app`` is
cheap because compiled routes are cached and grafted onto every new app. No
cross-test naming discipline is needed here — hardcoded names and global
collection assertions are safe. See ``tests/integration/conftest.py``.

Merge/conflict *semantics* are unit-tested against real git in
``tests/unit/test_conflict_ops.py`` and ``tests/unit/test_branch_ops.py``;
these tests pin the API wiring (status codes, response schema, worktree
lookup). The worktree spawn (create + start + drain) dominates each test's
cost, so facets of the same response are asserted together in one test.
"""

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from tests.integration.git_helpers import _commit_file, _git
from tests.integration.graph_merge_setup import create_paused_graph_run
from tests.integration.signal_helpers import DrainFn
from orchestrator.graph_runtime import GraphConflictResolutionJobs
from orchestrator.runners import (
    AgentRunnerInfo,
    ExecutionContext,
    ExecutionResult,
    RunnerRuntimeObservationCapability,
)
from orchestrator.config.enums import AgentRunnerType


# Fixtures (client_with_repo, git_repo, _shared_app_fixture) come from
# tests/integration/conftest.py. See that module for isolation guarantees.


@pytest.fixture
async def client_repo_app(
    client_with_repo: tuple[AsyncClient, Path, DrainFn],
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> AsyncGenerator[tuple[AsyncClient, Path, DrainFn, Any], None]:
    client, repo, drain = client_with_repo
    yield client, repo, drain, _shared_app_fixture[4]


async def _create_and_start_run(
    client: AsyncClient, project_path: Path, drain: DrainFn, app: Any
) -> dict[str, Any]:
    """Prepare a paused graph run with a real branch and worktree."""
    _ = drain
    return await create_paused_graph_run(app, client, project_path)


async def _setup_conflict(
    client: AsyncClient,
    repo: Path,
    drain: DrainFn,
    app: Any,
    *filenames: str,
) -> tuple[str, Path]:
    """Create a run and trigger a conflicting back-merge.

    Both branches add each file (default: conflict.py) with different content.
    Returns (run_id, worktree_path).
    """
    run_data = await _create_and_start_run(client, repo, drain, app)
    run_id = run_data["id"]
    worktree_path = Path(run_data["worktree_path"])

    for filename in filenames or ("conflict.py",):
        _commit_file(worktree_path, filename, "x = 'run_version'\n", f"Run: add {filename}")
        _commit_file(repo, filename, "x = 'main_version'\n", f"Main: add {filename}")

    back_merge_resp = await client.post(f"/api/runs/{run_id}/back-merge")
    assert back_merge_resp.status_code == 200
    assert back_merge_resp.json()["status"] == "conflicts"

    return run_id, worktree_path


class ScriptedConflictRunner:
    """A real-file runner for the review job's API acceptance path."""

    def __init__(self, *, resolve: bool = True, stage_markers: bool = False) -> None:
        self._resolve = resolve
        self._stage_markers = stage_markers

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="scripted conflict resolver",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning", reason="Runs in this test process"
            ),
        )

    async def execute(
        self, context: ExecutionContext, _on_checklist_update: Any, _on_submit: Any, **_kwargs: Any
    ) -> ExecutionResult:
        worktree = Path(context.working_dir)
        if self._resolve:
            (worktree / "conflict.py").write_text("x = 'resolved'\n")
            await asyncio.to_thread(_git, ["add", "conflict.py"], worktree)
        elif self._stage_markers:
            await asyncio.to_thread(_git, ["add", "conflict.py"], worktree)
        return ExecutionResult(success=True)

    async def cancel(self) -> None:
        return None

    def get_quota(self, _fetcher: Any = None) -> None:
        return None


async def test_agent_conflict_job_resolves_paused_graph_worktree(
    client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
) -> None:
    """The review action queues graph-owned work and reports its final result."""
    client, repo, drain, app = client_repo_app
    run_id, worktree = await _setup_conflict(client, repo, drain, app)
    route = f"/api/runs/{run_id}/review/conflicts/agent-resolve"
    response = await client.post(route, json={"agent_runner_type": "cli_subprocess"})
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    assert response.json()["status"] == "pending"
    assert (
        await client.post(route, json={"agent_runner_type": "cli_subprocess"})
    ).status_code == 409
    assert (await client.get(route)).json()["job_id"] == job_id
    readiness = await client.get(f"/api/runs/{run_id}/review/merge-readiness")
    gates = {gate["name"]: gate["status"] for gate in readiness.json()["gates"]}
    assert gates["no_active_jobs"] == "fail"
    assert (
        await client.post(
            f"/api/runs/{run_id}/review/conflicts/conflict.py/resolve",
            json={"resolutions": [{"block_index": 0, "choice": "ours"}]},
        )
    ).status_code == 409
    assert (await client.post(f"/api/runs/{run_id}/resume", json={})).status_code == 409

    jobs = GraphConflictResolutionJobs(
        app.state.session_factory,
        runner_factory=lambda _type, _config, _run: ScriptedConflictRunner(),
    )
    assert await jobs.has_active(run_id)
    task = await jobs.dispatch_one()
    assert task is not None
    await task

    detail = await client.get(f"{route}/{job_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "completed"
    assert not await jobs.has_active(run_id)
    assert (await client.get(f"/api/runs/{run_id}/review/conflicts")).json() == []
    assert (worktree / "conflict.py").read_text() == "x = 'resolved'\n"
    readiness = await client.get(f"/api/runs/{run_id}/review/merge-readiness")
    gates = {gate["name"]: gate["status"] for gate in readiness.json()["gates"]}
    assert gates["no_active_jobs"] == "pass"


async def test_agent_conflict_job_does_not_claim_success_while_conflicts_remain(
    client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
) -> None:
    """Each job that leaves a conflict fails with its reason, and another may be asked for."""
    client, repo, drain, app = client_repo_app
    run_id, _worktree = await _setup_conflict(client, repo, drain, app)
    route = f"/api/runs/{run_id}/review/conflicts/agent-resolve"

    async def job_result(runner: ScriptedConflictRunner) -> dict[str, Any]:
        response = await client.post(route, json={"agent_runner_type": "cli_subprocess"})
        assert response.status_code == 202
        jobs = GraphConflictResolutionJobs(
            app.state.session_factory, runner_factory=lambda _type, _config, _run: runner
        )
        task = await jobs.dispatch_one()
        assert task is not None
        await task
        assert not await jobs.has_active(run_id)
        return (await client.get(f"{route}/{response.json()['job_id']}")).json()

    untouched = await job_result(ScriptedConflictRunner(resolve=False))
    assert untouched["status"] == "failed"
    assert "unresolved merge conflicts" in untouched["error"]

    staged_markers = await job_result(ScriptedConflictRunner(resolve=False, stage_markers=True))
    assert staged_markers["status"] == "failed"
    assert "staged files with conflict markers" in staged_markers["error"]


# ---------------------------------------------------------------------------
# GET /api/runs/{run_id}/review/conflicts
# ---------------------------------------------------------------------------


class TestGetConflicts:
    async def test_conflicting_merge_reports_and_lists_each_file(
        self,
        client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
    ) -> None:
        """A conflicting back-merge names its files and commits nothing. The conflicts
        endpoint is empty before it, and lists each file with parsed blocks after it."""
        client, repo, drain, app = client_repo_app
        run_data = await _create_and_start_run(client, repo, drain, app)
        run_id = run_data["id"]
        worktree_path = Path(run_data["worktree_path"])

        resp = await client.get(f"/api/runs/{run_id}/review/conflicts")
        assert resp.status_code == 200
        assert resp.json() == []

        for name in ("alpha.py", "beta.py"):
            _commit_file(worktree_path, name, "x = 'run_version'\n", f"Run: add {name}")
            _commit_file(repo, name, "x = 'main_version'\n", f"Main: add {name}")
        resp = await client.post(f"/api/runs/{run_id}/back-merge")
        assert resp.status_code == 200
        merge = resp.json()
        assert merge["status"] == "conflicts"
        assert sorted(merge["conflict_files"]) == ["alpha.py", "beta.py"]
        assert merge["conflict_count"] == 2
        assert merge["merge_commit_sha"] is None

        resp = await client.get(f"/api/runs/{run_id}/review/conflicts")
        assert resp.status_code == 200
        files = resp.json()
        assert sorted(f["path"] for f in files) == ["alpha.py", "beta.py"]
        for listed in files:
            assert listed["status"] == "unresolved"
            assert listed["block_count"] >= 1
            block = listed["blocks"][0]
            assert block["index"] == 0
            assert "run_version" in block["ours_content"]
            assert "main_version" in block["theirs_content"]

    async def test_run_without_worktree_returns_409(
        self,
        client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
    ) -> None:
        """Conflicts endpoint on a run with no worktree returns 409."""
        client, repo, drain, app = client_repo_app
        resp = await client.post(
            "/api/runs",
            json={
                "routine_id": "simple-routine",
                "agent_runner_type": "cli_subprocess",
                "repo_name": repo.name,
                "branch": "main",
            },
        )
        assert resp.status_code == 201
        run_id = resp.json()["id"]

        resp = await client.get(f"/api/runs/{run_id}/review/conflicts")
        assert resp.status_code == 409

    async def test_run_not_found_returns_404(
        self,
        client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
    ) -> None:
        """Conflicts endpoint for a nonexistent run returns 404."""
        client, _repo, drain, _app = client_repo_app
        resp = await client.get("/api/runs/nonexistent-run-id/review/conflicts")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/conflicts/{file_path}/resolve
# ---------------------------------------------------------------------------


class TestResolveConflict:
    async def test_each_choice_writes_its_content_and_leaves_the_other_files_conflicted(
        self,
        client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
    ) -> None:
        client, repo, drain, app = client_repo_app
        run_id, worktree_path = await _setup_conflict(
            client, repo, drain, app, "ours.py", "theirs.py", "manual.py"
        )
        manual = {"choice": "manual", "manual_content": "x = 'manually_resolved'\n"}

        for name, resolution, content, remaining in (
            ("ours.py", {"choice": "ours"}, "x = 'run_version'\n", 2),
            ("theirs.py", {"choice": "theirs"}, "x = 'main_version'\n", 1),
            ("manual.py", manual, "x = 'manually_resolved'\n", 0),
        ):
            resp = await client.post(
                f"/api/runs/{run_id}/review/conflicts/{name}/resolve",
                json={"resolutions": [{"block_index": 0, **resolution}]},
            )
            assert resp.status_code == 200, (name, resp.text)
            data = resp.json()
            assert (data["path"], data["status"]) == (name, "resolved")
            assert data["remaining_conflicts"] == remaining, name
            assert (worktree_path / name).read_text() == content

    async def test_an_invalid_resolution_is_refused_and_changes_nothing(
        self,
        client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
    ) -> None:
        """An unknown choice, or manual without content, is 422. A file without conflicts is 404."""
        client, repo, drain, app = client_repo_app
        run_id, worktree_path = await _setup_conflict(client, repo, drain, app)
        conflicted = (worktree_path / "conflict.py").read_text()

        for name, choice, status in (
            ("conflict.py", "invalid_choice", 422),
            ("conflict.py", "manual", 422),
            ("nonexistent.py", "ours", 404),
        ):
            resp = await client.post(
                f"/api/runs/{run_id}/review/conflicts/{name}/resolve",
                json={"resolutions": [{"block_index": 0, "choice": choice}]},
            )
            assert resp.status_code == status, (name, choice, resp.text)
        assert (worktree_path / "conflict.py").read_text() == conflicted


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/revert-back-merge
# ---------------------------------------------------------------------------


class TestRevertBackMerge:
    async def test_clean_merge_is_committed_and_only_then_can_be_reverted(
        self,
        client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
    ) -> None:
        """A clean back-merge moves the worktree to a merge commit. Reverting names that
        commit and moves the worktree to a new head. Before it there is nothing to revert."""
        client, repo, drain, app = client_repo_app
        run_data = await _create_and_start_run(client, repo, drain, app)
        run_id = run_data["id"]
        worktree_path = Path(run_data["worktree_path"])

        # Both branches diverge, so the merge is a real merge commit.
        _commit_file(worktree_path, "run_change.py", "run = 1\n", "Run: add run_change.py")
        _commit_file(repo, "main_extra.py", "extra = 1\n", "Main: add main_extra.py")

        # HEAD is a regular (non-merge) commit
        resp = await client.post(f"/api/runs/{run_id}/review/revert-back-merge")
        assert resp.status_code == 409

        resp = await client.post(f"/api/runs/{run_id}/back-merge")
        assert resp.status_code == 200
        merge = resp.json()
        assert merge["status"] == "clean"
        assert merge["conflict_files"] == []
        assert merge["conflict_count"] == 0
        assert len(merge["merge_commit_sha"]) == 40
        assert _git(["rev-parse", "HEAD"], cwd=worktree_path) == merge["merge_commit_sha"]

        resp = await client.post(f"/api/runs/{run_id}/review/revert-back-merge")
        assert resp.status_code == 200
        reverted = resp.json()
        assert reverted["reverted_commit"] == merge["merge_commit_sha"]
        assert reverted["new_head"] != merge["merge_commit_sha"]
        assert len(reverted["new_head"]) == 40
        assert _git(["rev-parse", "HEAD"], cwd=worktree_path) == reverted["new_head"]

    async def test_revert_run_not_found_returns_404(
        self,
        client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
    ) -> None:
        """Revert on a nonexistent run returns 404."""
        client, _repo, drain, _app = client_repo_app
        resp = await client.post("/api/runs/nonexistent-run-id/review/revert-back-merge")
        assert resp.status_code == 404

    async def test_revert_run_without_worktree_returns_409(
        self,
        client_repo_app: tuple[AsyncClient, Path, DrainFn, Any],
    ) -> None:
        """Revert on a run without a worktree returns 409."""
        client, repo, drain, app = client_repo_app
        resp = await client.post(
            "/api/runs",
            json={
                "routine_id": "simple-routine",
                "agent_runner_type": "cli_subprocess",
                "repo_name": repo.name,
                "branch": "main",
            },
        )
        assert resp.status_code == 201
        run_id = resp.json()["id"]

        resp = await client.post(f"/api/runs/{run_id}/review/revert-back-merge")
        assert resp.status_code == 409
