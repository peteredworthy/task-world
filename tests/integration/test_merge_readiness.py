"""Integration tests for merge readiness endpoint and merge-back strategy.

Covers:
- Gate computation in various states (all pass, conflicts fail, divergence fail)
- Merge with squash creates single commit
- Merge with merge strategy preserves history, and is refused if that history has a secret
- 409 when gates are unmet or the run is not completed

Each test gets its own FastAPI app and in-memory database; ``create_app`` is
cheap because compiled routes are cached and grafted onto every new app. No
cross-test naming discipline is needed here — hardcoded names and global
collection assertions are safe. See ``tests/integration/conftest.py``.

Gate/merge *semantics* are unit-tested in ``tests/unit/test_merge_readiness.py``
and ``tests/unit/test_branch_ops.py``; these tests pin the API wiring. The
worktree spawn dominates each test's cost, so gate states that share a setup
are asserted in sequence over one run.
"""

import base64
import hashlib
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response

from orchestrator.graph import Actor, ActorKind, EventEnvelope, FakeClock
from orchestrator.graph_runtime import GraphEventStore

from tests.integration.graph_merge_setup import (
    complete_graph_run,
    create_active_empty_graph_run,
    create_paused_graph_run,
    finalize_graph_run,
)
from tests.integration.git_helpers import _commit_file, _git
from tests.integration.signal_helpers import DrainFn

# Shared app + git_repo come from tests/integration/conftest.py.


@pytest.fixture
async def app_and_client(
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
    git_repo: Path,
) -> AsyncGenerator[tuple[AsyncClient, Path, Any, DrainFn], None]:
    """Adapter: (client, git_repo, app, drain) shape this module expects."""
    client, drain, _, _, app = _shared_app_fixture
    yield client, git_repo, app, drain


# ---------------------------------------------------------------------------
# Gate computation tests
# ---------------------------------------------------------------------------


async def test_merge_readiness_passes_until_an_agent_holds_a_lease(
    app_and_client: tuple[AsyncClient, Path, Any, DrainFn],
) -> None:
    """All gates pass in a clean state, though merge-back still returns 409 while the
    run is not COMPLETED. An agent's lease fails its gate until it is released."""
    client, repo, app, _ = app_and_client
    run_data = await create_paused_graph_run(app, client, repo)
    run_id = run_data["id"]

    resp = await client.get(f"/api/runs/{run_id}/review/merge-readiness")
    assert resp.status_code == 200
    data = resp.json()

    # All gates should be 'pass' with simple-routine (no auto_verify)
    gate_map = {g["name"]: g["status"] for g in data["gates"]}
    assert gate_map["no_unresolved_conflicts"] == "pass"
    assert gate_map["tests_pass"] == "pass"  # no tests configured = pass
    assert gate_map["no_active_jobs"] == "pass"
    # clean_merge passes because run branch is not behind source
    assert gate_map["clean_merge"] == "pass"

    # ready is True only when all gates are 'pass'
    assert data["ready"] is True

    # Verify response has correct structure
    assert "ready" in data
    assert "gates" in data
    assert len(data["gates"]) == 4
    for gate in data["gates"]:
        assert "name" in gate
        assert "status" in gate
        assert "description" in gate

    # Even with all gates green, an ACTIVE (non-completed) run cannot merge back
    resp = await client.post(
        f"/api/runs/{run_id}/merge-back",
        json={"strategy": "squash"},
    )
    assert resp.status_code == 409
    assert "COMPLETED" in resp.json()["detail"]

    # An active graph lease blocks readiness without a legacy executor job
    async def append_lease_event(event_type: str) -> None:
        async with app.state.session_factory() as session:
            store = GraphEventStore(session)
            position = await store.current_position(run_id)
            await store.append_events(
                run_id,
                position,
                [
                    EventEnvelope(
                        event_id=f"review-{event_type}-{run_id}",
                        run_id=run_id,
                        position=position + 1,
                        event_type=event_type,
                        schema_version=1,
                        actor=Actor(kind=ActorKind.CONTROLLER),
                        timestamp=FakeClock().now(),
                        payload={"lease_id": "review-lease", "node_id": "review-worker"},
                    )
                ],
            )
            await session.commit()

    await append_lease_event("lease_granted")
    response = await client.get(f"/api/runs/{run_id}/review/merge-readiness")
    assert response.status_code == 200
    gates = {gate["name"]: gate["status"] for gate in response.json()["gates"]}
    assert gates["no_active_jobs"] == "fail"

    await append_lease_event("lease_released")
    response = await client.get(f"/api/runs/{run_id}/review/merge-readiness")
    assert response.status_code == 200
    gates = {gate["name"]: gate["status"] for gate in response.json()["gates"]}
    assert gates["no_active_jobs"] == "pass"


async def test_readiness_gates_through_conflict_lifecycle(
    app_and_client: tuple[AsyncClient, Path, Any, DrainFn],
) -> None:
    """A graph run reports conflict gates before and after back-merge."""
    client, repo, app, _ = app_and_client
    run_data = await create_paused_graph_run(app, client, repo)
    run_id = run_data["id"]
    worktree_path = Path(run_data["worktree_path"])

    # Both branches modify the same file differently — conflicting divergence
    _commit_file(worktree_path, "shared.py", "x = 'run version'\n", "Run: shared.py")
    _commit_file(repo, "shared.py", "x = 'main version'\n", "Main: shared.py")

    # Before any back-merge: a merge would conflict → clean_merge fails
    resp = await client.get(f"/api/runs/{run_id}/review/merge-readiness")
    assert resp.status_code == 200
    data = resp.json()
    gate_map = {g["name"]: g["status"] for g in data["gates"]}
    assert gate_map["clean_merge"] == "fail"
    assert data["ready"] is False

    # Back-merge puts conflict markers in the worktree
    back_merge_resp = await client.post(f"/api/runs/{run_id}/back-merge")
    assert back_merge_resp.status_code == 200
    assert back_merge_resp.json()["status"] == "conflicts"

    resp = await client.get(f"/api/runs/{run_id}/review/merge-readiness")
    assert resp.status_code == 200
    data = resp.json()
    gate_map = {g["name"]: g["status"] for g in data["gates"]}
    assert gate_map["no_unresolved_conflicts"] == "fail"
    assert data["ready"] is False

    branch_response = await client.get(f"/api/runs/{run_id}/branch-status")
    assert branch_response.status_code == 200
    assert branch_response.json()["merge_disposition"]["status"] in {"dirty", "blocked"}

    # A paused graph run also cannot merge back until graph completion.
    resp = await client.post(
        f"/api/runs/{run_id}/merge-back",
        json={"strategy": "squash"},
    )
    assert resp.status_code == 409
    assert "COMPLETED" in resp.json()["detail"]


async def test_branch_status_reports_each_truthful_merge_disposition(
    app_and_client: tuple[AsyncClient, Path, Any, DrainFn],
) -> None:
    """A zero-ahead branch is not called merged without a durable merge receipt."""
    client, repo, app, _ = app_and_client
    run_data = await create_active_empty_graph_run(app, client, repo)
    run_id = run_data["id"]
    worktree_path = Path(run_data["worktree_path"])

    async def disposition() -> dict[str, Any]:
        response = await client.get(f"/api/runs/{run_id}/branch-status")
        assert response.status_code == 200
        return response.json()["merge_disposition"]

    blocked = await disposition()
    assert blocked["status"] == "blocked"
    assert "active" in blocked["reason"]

    await complete_graph_run(app, client, run_id)
    unfinalized = await disposition()
    assert unfinalized["status"] == "unfinalized"

    await finalize_graph_run(app, client, run_id, worktree_path)
    no_changes = await disposition()
    assert no_changes["status"] == "no_changes"
    assert "no commits" in no_changes["reason"]

    _commit_file(worktree_path, "ready.py", "ready = True\n", "Create mergeable run change")
    late_write = await disposition()
    assert late_write["status"] == "blocked"
    assert "accepted" in late_write["reason"]


async def test_only_the_accepted_tree_can_be_squash_merged(
    app_and_client: tuple[AsyncClient, Path, Any, DrainFn],
) -> None:
    """Uncommitted and committed late writes each block an accepted graph tree. Once they
    are gone it merges, as one commit, and the branch reports that merge. An edit in the
    main checkout is named in the refusal, and kept when the caller asks to stash it."""
    client, repo, app, _ = app_and_client
    run_data = await create_active_empty_graph_run(app, client, repo)
    run_id = run_data["id"]
    worktree_path = Path(run_data["worktree_path"])
    _commit_file(worktree_path, "ready.py", "ready = True\n", "Create mergeable run change")
    _commit_file(worktree_path, "second.py", "second = True\n", "Add a second commit")
    await complete_graph_run(app, client, run_id)
    await finalize_graph_run(app, client, run_id, worktree_path)

    async def disposition() -> dict[str, Any]:
        response = await client.get(f"/api/runs/{run_id}/branch-status")
        assert response.status_code == 200
        return response.json()["merge_disposition"]

    async def squash(**options: str) -> Response:
        return await client.post(
            f"/api/runs/{run_id}/merge-back", json={"strategy": "squash", **options}
        )

    assert (await disposition())["status"] == "ready"

    dirty_path = worktree_path / "ready.py"
    dirty_path.write_text("ready = False\n")
    assert (await disposition())["status"] == "dirty"
    dirty_path.write_text("ready = True\n")
    assert (await disposition())["status"] == "ready"

    _commit_file(worktree_path, "late.py", "answer = 2\n", "Late write")
    changed = await disposition()
    assert changed["status"] == "blocked"
    assert "accepted" in changed["reason"]
    assert (await squash()).status_code == 409
    _git(["reset", "--hard", "HEAD~1"], cwd=worktree_path)

    (repo / "README.md").write_text("edited in the main checkout\n")
    refused = await squash()
    assert refused.status_code == 409
    assert refused.json()["dirty_files"] == ["README.md"]

    merged = await squash(dirty_action="stash")
    assert merged.status_code == 200, merged.text
    assert (repo / "README.md").read_text() == "edited in the main checkout\n"
    assert _git(["stash", "list"], cwd=repo) == ""
    assert merged.json()["strategy"] == "squash"
    assert merged.json()["merge_commit"] is not None
    merged_disposition = await disposition()
    assert merged_disposition["status"] == "merged"
    assert merged_disposition["merge_commit"] == merged.json()["merge_commit"]
    # The source branch has only its initial commit and the squash commit.
    assert len(_git(["log", "--oneline"], cwd=repo).splitlines()) == 2


# ---------------------------------------------------------------------------
# Merge strategy tests
# ---------------------------------------------------------------------------


async def test_merge_back_with_strategy_merge(
    app_and_client: tuple[AsyncClient, Path, Any, DrainFn],
) -> None:
    """Merge strategy preserves full run branch commit history on source branch."""
    client, repo, app, _ = app_and_client
    run_data = await create_active_empty_graph_run(app, client, repo)
    run_id = run_data["id"]
    worktree_path = Path(run_data["worktree_path"])

    # Make two commits on the run branch
    _commit_file(worktree_path, "feat_x.py", "x = 10\n", "Add feat_x.py")
    _commit_file(worktree_path, "feat_y.py", "y = 20\n", "Add feat_y.py")

    await complete_graph_run(app, client, run_id)
    await finalize_graph_run(app, client, run_id, worktree_path)

    resp = await client.post(
        f"/api/runs/{run_id}/merge-back",
        json={"strategy": "merge"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["strategy"] == "merge"
    assert data["merge_commit"] is not None

    # Merge: initial + 2 feature commits + 1 merge commit = 4
    log = _git(["log", "--oneline"], cwd=repo)
    lines = [ln for ln in log.strip().split("\n") if ln]
    assert len(lines) == 4


async def test_merge_that_would_bring_a_secret_is_refused_and_a_squash_leaves_it_behind(
    app_and_client: tuple[AsyncClient, Path, Any, DrainFn],
) -> None:
    """The run's final files are clean, but one of its commits still holds the key."""
    client, repo, app, _ = app_and_client
    run_data = await create_active_empty_graph_run(app, client, repo)
    run_id = run_data["id"]
    worktree_path = Path(run_data["worktree_path"])
    key = "KEY=" + base64.b64encode(hashlib.sha512(b"not a real key").digest()).decode()
    secret_commit = _commit_file(worktree_path, ".env", key + "\n", "Add settings")
    _git(["rm", "-q", ".env"], cwd=worktree_path)
    _commit_file(worktree_path, "feat.py", "x = 10\n", "Remove settings, add feature")
    await complete_graph_run(app, client, run_id)
    await finalize_graph_run(app, client, run_id, worktree_path)
    before = _git(["rev-parse", "main"], cwd=repo)
    # The refusal comes before anything in the main checkout is looked at or moved.
    (repo / "README.md").write_text("edited in the main checkout\n")

    refused = await client.post(
        f"/api/runs/{run_id}/merge-back", json={"strategy": "merge", "dirty_action": "stash"}
    )

    assert refused.status_code == 409
    assert refused.json()["error"] == "secret_in_run_history"
    assert refused.json()["secrets"] == [
        {"path": ".env", "commit": secret_commit, "in_result": False}
    ]
    assert "squash" in refused.json()["message"]
    assert key not in refused.text
    assert _git(["rev-parse", "main"], cwd=repo) == before
    assert (repo / "README.md").read_text() == "edited in the main checkout\n"

    merged = await client.post(
        f"/api/runs/{run_id}/merge-back", json={"strategy": "squash", "dirty_action": "stash"}
    )

    assert merged.status_code == 200, merged.text
    assert (repo / "feat.py").read_text() == "x = 10\n"
    assert _git(["log", "--format=%s", "main", "--", ".env"], cwd=repo) == ""
    assert secret_commit not in _git(["rev-list", "main"], cwd=repo)
