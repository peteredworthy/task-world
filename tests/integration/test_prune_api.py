"""Integration tests for prune API endpoints.

Tests POST /api/runs/{run_id}/review/prune/preview,
      POST /api/runs/{run_id}/review/prune/apply, and
      POST /api/runs/{run_id}/review/revert-file.

Uses real git repos via tmp_path fixtures; no mocking.

Each test gets its own FastAPI app and in-memory database; ``create_app`` is
cheap because compiled routes are cached and grafted onto every new app. No
cross-test naming discipline is needed here — hardcoded names and global
collection assertions are safe. See ``tests/integration/conftest.py``.

Prune/revert *semantics* are unit-tested against real git in
``tests/unit/test_prune_ops.py``; these tests pin the API wiring. The
worktree spawn (create + start + drain) dominates each test's cost, so
read-only preview facets share one setup, and sequential mutations
(apply, revert) are chained on one run where they don't interfere.
"""

import shutil
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response

from orchestrator.api.app import create_app
from orchestrator.config import RoutineSource
from orchestrator.db import init_db
from orchestrator.workflow import InMemorySignalTransport

from tests.integration.git_helpers import _commit_file, _git
from tests.integration.graph_merge_setup import create_active_empty_graph_run
from tests.integration.signal_helpers import DrainFn, make_drain_fn


FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def _shared_app_fixture(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncGenerator[tuple[AsyncClient, DrainFn, Path, Path, Any], None]:
    """A fresh FastAPI app + in-memory DB per test, built from cached routes.

    See ``tests/integration/conftest.py`` for the isolation model.
    """
    from orchestrator.config.global_config import GlobalConfig, PathsConfig

    base = tmp_path_factory.mktemp("prune_api_shared")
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


_repo_counter = 0


@pytest.fixture
def git_repo(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    _base_repo: Path,
) -> Path:
    """Create a uniquely-named git repo inside the shared repos_dir.

    Uses shutil.copytree from the session-scoped base repo instead of
    git init + config + commit (saves ~150 ms per test).
    """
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
    """Test client backed by the shared app, with a per-test git repo."""
    client, drain, _, _, _ = _shared_app_fixture
    yield client, git_repo, drain


async def _run_with_changes(app: Any, client: AsyncClient, repo: Path) -> tuple[str, Path]:
    """A run whose branch adds two files and changes two that main already has.

    hunky.py gains one line near its top (hunk 0) and two near its end (hunk 1).
    adj.py gains A, B and C as its lines 2, 3 and 4.
    """
    lines = [f"line{i}\n" for i in range(1, 25)]
    _commit_file(repo, "hunky.py", "".join(lines), "Add hunky.py to main")
    _commit_file(repo, "adj.py", "before\nafter\n", "Add adj.py to main")
    run_data = await create_active_empty_graph_run(app, client, repo)
    worktree_path = Path(run_data["worktree_path"])
    changed = {
        "prune_me.py": "x = 1\ny = 2\n",
        "keep_me.py": "keep\n",
        "hunky.py": "".join([*lines[:1], "HUNK0\n", *lines[1:18], "HUNK1\n", "END\n", *lines[18:]]),
        "adj.py": "before\nA\nB\nC\nafter\n",
    }
    for name, content in changed.items():
        (worktree_path / name).write_text(content)
    _git(["add", "."], cwd=worktree_path)
    _git(["commit", "-m", "Change four files"], cwd=worktree_path)
    return run_data["id"], worktree_path


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/prune/preview
# ---------------------------------------------------------------------------


class TestPrunePreview:
    async def test_preview_counts_exactly_the_selection_and_changes_nothing(
        self,
        client_with_repo: tuple[AsyncClient, Path, DrainFn],
        _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    ) -> None:
        client, repo, _drain = client_with_repo
        run_id, worktree_path = await _run_with_changes(_shared_app_fixture[4], client, repo)
        head_before = _git(["rev-parse", "HEAD"], cwd=worktree_path)

        async def preview(*files: dict[str, Any]) -> dict[str, Any]:
            resp = await client.post(
                f"/api/runs/{run_id}/review/prune/preview",
                json={"scope": "aggregate", "files": list(files)},
            )
            assert resp.status_code == 200, (files, resp.text)
            return resp.json()

        def counts(data: dict[str, Any]) -> tuple[int, int, int]:
            return data["files_affected"], data["hunks_removed"], data["lines_removed"]

        assert counts(await preview()) == (0, 0, 0)

        whole_file = await preview({"path": "prune_me.py", "mode": "file"})
        assert counts(whole_file) == (1, 1, 2)
        assert "prune_me.py" not in whole_file["resulting_diff"]
        assert "keep_me.py" in whole_file["resulting_diff"]

        first_hunk = await preview({"path": "hunky.py", "mode": "hunk", "hunks": [0]})
        assert counts(first_hunk) == (1, 1, 1)
        second_hunk = await preview({"path": "hunky.py", "mode": "hunk", "hunks": [1]})
        assert counts(second_hunk) == (1, 1, 2)

        one_line = await preview(
            {"path": "adj.py", "mode": "line", "lines": [{"start": 2, "end": 2}]}
        )
        assert (one_line["files_affected"], one_line["lines_removed"]) == (1, 1)

        assert _git(["rev-parse", "HEAD"], cwd=worktree_path) == head_before
        assert _git(["status", "--porcelain"], cwd=worktree_path) == ""

    async def test_preview_run_not_found_returns_404(
        self, client_with_repo: tuple[AsyncClient, Path, DrainFn]
    ) -> None:
        client, _repo, drain = client_with_repo
        resp = await client.post(
            "/api/runs/nonexistent-run-id/review/prune/preview",
            json={"scope": "aggregate", "files": []},
        )
        assert resp.status_code == 404

    async def test_preview_no_worktree_returns_409(
        self, client_with_repo: tuple[AsyncClient, Path, DrainFn]
    ) -> None:
        """Preview on a DRAFT run (no worktree) returns 409."""
        client, repo, drain = client_with_repo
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

        resp = await client.post(
            f"/api/runs/{run_id}/review/prune/preview",
            json={"scope": "aggregate", "files": []},
        )
        assert resp.status_code == 409


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/prune/apply
# ---------------------------------------------------------------------------


class TestPruneApply:
    async def test_apply_commits_exactly_the_selection(
        self,
        client_with_repo: tuple[AsyncClient, Path, DrainFn],
        _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    ) -> None:
        """Each mode removes its own selection, each from a file of its own, and commits."""
        client, repo, _drain = client_with_repo
        run_id, worktree_path = await _run_with_changes(_shared_app_fixture[4], client, repo)

        async def apply(*files: dict[str, Any]) -> Response:
            return await client.post(
                f"/api/runs/{run_id}/review/prune/apply",
                json={"scope": "aggregate", "files": list(files)},
            )

        head_before = _git(["rev-parse", "HEAD"], cwd=worktree_path)
        assert (await apply()).status_code == 400
        assert _git(["rev-parse", "HEAD"], cwd=worktree_path) == head_before

        # An added file is removed, and nothing else changes
        resp = await apply({"path": "prune_me.py", "mode": "file"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert (data["files_affected"], data["lines_removed"]) == (1, 2)
        assert isinstance(data["event_id"], str)
        assert len(data["commit_sha"]) == 40 and data["commit_sha"] != head_before
        assert _git(["rev-parse", "HEAD"], cwd=worktree_path) == data["commit_sha"]
        changed = _git(["diff", "--name-status", head_before, "HEAD"], cwd=worktree_path)
        assert changed.split() == ["D", "prune_me.py"]

        # One hunk of two
        resp = await apply({"path": "hunky.py", "mode": "hunk", "hunks": [1]})
        assert resp.status_code == 200, resp.text
        content = (worktree_path / "hunky.py").read_text()
        assert "HUNK0" in content
        assert "HUNK1" not in content and "END" not in content

        # One line between two other added lines
        resp = await apply({"path": "adj.py", "mode": "line", "lines": [{"start": 3, "end": 3}]})
        assert resp.status_code == 200, resp.text
        assert (worktree_path / "adj.py").read_text() == "before\nA\nC\nafter\n"

        # A changed file goes back to its content on main
        resp = await apply({"path": "adj.py", "mode": "file"})
        assert resp.status_code == 200, resp.text
        assert (worktree_path / "adj.py").read_text() == "before\nafter\n"

    async def test_apply_run_not_found_returns_404(
        self, client_with_repo: tuple[AsyncClient, Path, DrainFn]
    ) -> None:
        client, _repo, drain = client_with_repo
        resp = await client.post(
            "/api/runs/nonexistent/review/prune/apply",
            json={"scope": "aggregate", "files": []},
        )
        assert resp.status_code == 404

    async def test_apply_no_worktree_returns_409(
        self, client_with_repo: tuple[AsyncClient, Path, DrainFn]
    ) -> None:
        client, repo, drain = client_with_repo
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

        resp = await client.post(
            f"/api/runs/{run_id}/review/prune/apply",
            json={"scope": "aggregate", "files": []},
        )
        assert resp.status_code == 409


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/revert-file
# ---------------------------------------------------------------------------


class TestRevertFileEndpoint:
    async def test_revert_file_lifecycle(
        self,
        client_with_repo: tuple[AsyncClient, Path, DrainFn],
        _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    ) -> None:
        """Revert over one run: a body without file_path is a 422, a file with no
        change to revert is a 500 (GitCommandError), reverting an added file removes
        it (new commit, full response schema), and a follow-up revert restores a
        modified file to its base content."""
        client, repo, drain = client_with_repo
        run_data = await create_active_empty_graph_run(_shared_app_fixture[4], client, repo)
        run_id = run_data["id"]
        worktree_path = Path(run_data["worktree_path"])

        # Missing file_path → 422 (mutates nothing)
        resp = await client.post(
            f"/api/runs/{run_id}/review/revert-file",
            json={},
        )
        assert resp.status_code == 422

        # README.md has no changes on the run branch — already at base
        resp = await client.post(
            f"/api/runs/{run_id}/review/revert-file",
            json={"file_path": "README.md"},
        )
        assert resp.status_code == 500

        _commit_file(worktree_path, "fresh.py", "new code\n", "Add fresh.py")
        assert (worktree_path / "fresh.py").exists()
        head_before = _git(["rev-parse", "HEAD"], cwd=worktree_path)

        resp = await client.post(
            f"/api/runs/{run_id}/review/revert-file",
            json={"file_path": "fresh.py"},
        )
        assert resp.status_code == 200
        data = resp.json()
        required = {"commit_sha", "file_path", "reverted_to"}
        assert required.issubset(set(data.keys()))
        assert data["file_path"] == "fresh.py"
        assert isinstance(data["reverted_to"], str)
        assert len(data["reverted_to"]) == 40
        head_after = _git(["rev-parse", "HEAD"], cwd=worktree_path)
        assert head_after != head_before
        assert data["commit_sha"] == head_after
        assert len(data["commit_sha"]) == 40
        assert not (worktree_path / "fresh.py").exists()

        # Second revert on the same run restores a modified file to base
        (worktree_path / "README.md").write_text("# Modified\nmore lines\n")
        _git(["add", "README.md"], cwd=worktree_path)
        _git(["commit", "-m", "Modify README"], cwd=worktree_path)

        resp = await client.post(
            f"/api/runs/{run_id}/review/revert-file",
            json={"file_path": "README.md"},
        )
        assert resp.status_code == 200
        assert (worktree_path / "README.md").read_text() == "# Test\n"

    async def test_revert_run_not_found_returns_404(
        self, client_with_repo: tuple[AsyncClient, Path, DrainFn]
    ) -> None:
        client, _repo, drain = client_with_repo
        resp = await client.post(
            "/api/runs/nonexistent/review/revert-file",
            json={"file_path": "any.py"},
        )
        assert resp.status_code == 404

    async def test_revert_no_worktree_returns_409(
        self, client_with_repo: tuple[AsyncClient, Path, DrainFn]
    ) -> None:
        client, repo, drain = client_with_repo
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

        resp = await client.post(
            f"/api/runs/{run_id}/review/revert-file",
            json={"file_path": "any.py"},
        )
        assert resp.status_code == 409
