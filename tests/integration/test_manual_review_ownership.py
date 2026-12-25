"""Manual review ownership through the HTTP API and a disposable Git checkout."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response

from orchestrator.api.app import create_app
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import GlobalConfig, PathsConfig
from orchestrator.db import SqliteEventStore, init_db
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    OutboxDispatcher,
    seed_run,
)
from orchestrator.workflow import (
    GraphSemanticWorkspaceObserved,
    GraphSubmissionGateAudited,
    RunWorktreeCommitCompleted,
    RunWorktreeCommitRequested,
    WorkflowEvent,
    WorktreeMutationCoordinator,
)
from tests.integration.git_helpers import _commit_file, _git, _init_repo
from tests.integration.graph_merge_setup import create_active_empty_graph_run
from tests.integration.test_graph_run_driver import (
    AgentFactory,
    FixedClock,
    HoldingSubmitAgent,
    SequentialIds,
    _create_graph_run,
    _routine,
)

pytestmark = pytest.mark.graph_qualification


@dataclass
class Review:
    client: AsyncClient
    app: Any
    run_id: str
    checkout: Path

    def state(self) -> tuple[bytes, str, str]:
        """The file under review, the unstaged changes, and the commit and index (by object id)."""
        return (
            (self.checkout / "README.md").read_bytes(),
            _git(["diff"], cwd=self.checkout),
            _git(["status", "--porcelain=v2", "--branch"], cwd=self.checkout),
        )

    async def post(self, endpoint: str, body: dict[str, Any]) -> Response:
        return await self.client.post(f"/api/runs/{self.run_id}/review/{endpoint}", json=body)

    async def append(self, event: WorkflowEvent) -> None:
        async with self.app.state.session_factory() as session:
            await SqliteEventStore(session).append(event)
            await session.commit()

    async def record_gate(self, state: str = "workspace_cleanup") -> None:
        root = self.checkout.parent / "gate-review-owner"
        await self.append(
            GraphSubmissionGateAudited(
                run_id=self.run_id,
                node_id="worker",
                execution_id="gate-execution",
                phase="gate_ownership",
                base_snapshot_id="baseline",
                base_tree_sha=_git(["rev-parse", "HEAD^{tree}"], cwd=self.checkout),
                status=state,
                report={
                    "ownership_id": "review-owner",
                    "phase": "submission",
                    "state": state,
                    "command": "true",
                    "command_source": "node_acceptance_commands",
                    "timeout_seconds": 1,
                    "workspace_root": str(root),
                    "checkout": str(root / "snapshot"),
                },
            )
        )


@pytest.fixture
async def review_app(tmp_path: Path) -> AsyncIterator[tuple[AsyncClient, Any, Path]]:
    # File-backed SQLite gives concurrent HTTP requests separate connections.
    repos = tmp_path / "repos"
    repo = repos / "project"
    repo.mkdir(parents=True)
    _init_repo(repo)
    _commit_file(repo, "lines.txt", "keep this\n", "Add base line")
    app = create_app(
        db_path=str(tmp_path / "review.db"),
        global_config=GlobalConfig(
            paths=PathsConfig(repos_dir=str(repos), worktrees_dir=str(tmp_path / "worktrees"))
        ),
    )
    await init_db(app.state.engine)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client, app, repo
    finally:
        await app.state.engine.dispose()


@pytest.fixture
async def review(review_app: tuple[AsyncClient, Any, Path]) -> Review:
    client, app, repo = review_app
    run = await create_active_empty_graph_run(app, client, repo)
    checkout = Path(run["worktree_path"])
    _commit_file(checkout, "README.md", "# Changed\n", "Change README")
    _commit_file(checkout, "keep.txt", "Keep this change\n", "Add unselected file")
    return Review(client, app, run["id"], checkout)


REVERT = {"file_path": "README.md"}
PRUNE = {"scope": "aggregate", "files": [{"path": "README.md", "mode": "file"}]}


async def _assert_refused(review: Review, owner: str) -> None:
    before = review.state()
    for endpoint, body in (("revert-file", REVERT), ("prune/apply", PRUNE)):
        response = await review.post(endpoint, body)
        assert (response.status_code, review.state() == before) == (409, True), response.text
        assert "ownership conflict" in response.json()["detail"].lower()
        assert owner in response.json()["detail"].lower()


async def test_manual_review_refuses_each_unsettled_owner(review: Review) -> None:
    # Make both index and unstaged comparisons meaningful.
    readme = review.checkout / "README.md"
    readme.write_bytes(b"staged runner edits\n")
    _git(["add", "README.md"], cwd=review.checkout)
    readme.write_bytes(b"unstaged runner edits\n")
    await review.record_gate()
    await _assert_refused(review, "gate")

    before = review.state()
    response = await review.post("prune/preview", PRUNE)
    assert response.status_code == 200, response.text
    diff = response.json()["resulting_diff"]
    assert "keep.txt" in diff
    assert "README.md" not in diff
    assert review.state() == before
    await review.record_gate("workspace_settled")
    _git(["checkout", "HEAD", "--", "README.md"], cwd=review.checkout)

    root = review.checkout.parent / "semantic-review-owner"
    semantic = GraphSemanticWorkspaceObserved(
        run_id=review.run_id,
        node_id="worker",
        execution_id="semantic-execution",
        lease_id="released-lease",
        lease_generation=1,
        ownership_id="review-owner",
        workspace_root=str(root),
        checkout=str(root / "snapshot"),
        state="workspace_cleanup",
    )
    await review.append(semantic)
    await _assert_refused(review, "git checkout workspace")
    settled = semantic.model_dump(exclude={"event_type", "event_id"}) | {
        "state": "workspace_settled"
    }
    await review.append(GraphSemanticWorkspaceObserved.model_validate(settled))

    request = RunWorktreeCommitRequested(
        run_id=review.run_id,
        task_id="__run_finalization__",
        worktree_path=str(review.checkout),
        commit_type="graph_run_finalization",
        message="Commit accepted tree",
    )
    await review.append(request)
    await _assert_refused(review, "git checkout commit")
    await review.append(
        RunWorktreeCommitCompleted.model_validate(
            request.model_dump(exclude={"event_type", "event_id"})
        )
    )
    response = await review.post("revert-file", REVERT)
    assert response.status_code == 200, response.text


async def test_manual_review_refuses_live_runner(
    review_app: tuple[AsyncClient, Any, Path],
) -> None:
    client, app, git_repo = review_app
    run_id = str(uuid4())
    checkout = git_repo.parent / f"run-{run_id}"
    _git(["worktree", "add", "-b", f"orchestrator/run-{run_id}", str(checkout)], cwd=git_repo)
    _commit_file(checkout, "README.md", "# Changed\n", "Change README")
    review = Review(client, app, run_id, checkout)
    sessions = app.state.session_factory
    clock, ids, routine = FixedClock(), SequentialIds(), _routine()
    await _create_graph_run(sessions, routine, run_id=run_id, repo=checkout)
    seed = await seed_run(sessions, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(sessions, clock, ids, auto_dispatch=False)
    accepted = await controller.handle_command(run_id, seed.projection_position, "accept_run")
    started = await controller.handle_command(run_id, accepted.projection_position, "start")
    await controller.handle_command(
        run_id,
        started.projection_position,
        "schedule_tick",
        {"max_grants": 1, "lease_seconds": 60, "base_snapshot_id": "S0"},
    )
    agent = HoldingSubmitAgent()
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": agent}, []),
        worktree_path=checkout,
        artifact_store=FilesystemArtifactStore(checkout.parent / "artifacts"),
    )
    dispatcher = OutboxDispatcher(sessions, executor, clock)
    try:
        async with WorktreeMutationCoordinator().hold(checkout):
            await dispatcher.dispatch_pending(run_id=run_id)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(agent.started.wait(), timeout=0.1)
        await asyncio.wait_for(agent.started.wait(), timeout=5)
        await asyncio.wait_for(_assert_refused(review, "runner"), timeout=5)
    finally:
        agent.release.set()
        await executor.wait_for_all()


async def test_manual_review_waits_and_rereads_ownership(review: Review) -> None:
    class ObservedCoordinator(WorktreeMutationCoordinator):
        def __init__(self) -> None:
            self.waiting = asyncio.Queue[None]()

        @asynccontextmanager
        async def hold(
            self, worktree_path: str | Path, *, lock_file: str | Path | None = None
        ) -> AsyncIterator[None]:
            self.waiting.put_nowait(None)
            async with super().hold(worktree_path, lock_file=lock_file):
                yield

    mutations = ObservedCoordinator()
    review.app.dependency_overrides[WorktreeMutationCoordinator] = lambda: mutations
    before = review.state()
    async with WorktreeMutationCoordinator().hold(review.checkout):
        requests = [
            asyncio.create_task(review.post(endpoint, body))
            for endpoint, body in (("revert-file", REVERT), ("prune/apply", PRUNE))
        ]
        for _ in requests:
            await asyncio.wait_for(mutations.waiting.get(), timeout=5)
        assert all(not request.done() for request in requests)
        assert review.state() == before
        # Both requests have passed preflight and are entering the held lock.
        await review.record_gate()

    responses = await asyncio.gather(*requests)
    for response in responses:
        assert response.status_code == 409, response.text
        assert "gate" in response.json()["detail"].lower()
    assert review.state() == before

    await review.record_gate("workspace_settled")
    async with WorktreeMutationCoordinator().hold(review.checkout):
        request = asyncio.create_task(review.post("revert-file", REVERT))
        await asyncio.wait_for(mutations.waiting.get(), timeout=5)
        assert not request.done()
        assert review.state() == before
    response = await request
    assert response.status_code == 200, response.text
    assert response.json()["commit_sha"] == _git(["rev-parse", "HEAD"], cwd=review.checkout)
    assert (review.checkout / "README.md").read_bytes() == b"# Test\n"


async def test_manual_review_idle_prune_commits_all_selected_modes(review: Review) -> None:
    # Prune one whole file and one line in another file to exercise two commits.
    _commit_file(review.checkout, "lines.txt", "drop this\nkeep this\n", "Add two lines")
    head_before = _git(["rev-parse", "HEAD"], cwd=review.checkout)
    response = await review.post(
        "prune/apply",
        {
            "scope": "aggregate",
            "files": [
                {"path": "README.md", "mode": "file"},
                {"path": "lines.txt", "mode": "line", "lines": [{"start": 1, "end": 1}]},
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["commit_sha"] == _git(["rev-parse", "HEAD"], cwd=review.checkout)
    assert _git(["rev-list", "--count", f"{head_before}..HEAD"], cwd=review.checkout) == "2"
    assert (review.checkout / "README.md").read_bytes() == b"# Test\n"
    assert (review.checkout / "lines.txt").read_bytes() == b"keep this\n"
    assert (review.checkout / "keep.txt").read_bytes() == b"Keep this change\n"
