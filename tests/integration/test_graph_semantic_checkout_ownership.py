"""Interrupted semantic checkout preparation retains unconfirmed filter owners."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import RunStatus
from orchestrator.db import RunModel, create_engine, create_session_factory, init_db
from orchestrator.git import snapshot
from orchestrator.graph import project_graph_projection_snapshot
from orchestrator.graph_runtime import (
    GraphDispatchExecutor,
    OutboxDispatcher,
    ProcessQuiescenceError,
    RunnerOwnedProcessRegistry,
)
from orchestrator.graph_runtime.submission_gate import (
    cleanup_read_only_execution_workspace,
    prepare_read_only_execution_workspace,
)
from orchestrator.runners import seed_default_agents
from tests.integration.test_graph_run_driver import _workflow_events
from tests.integration.test_graph_runner_e2e import (
    AgentFactory,
    FixedClock,
    GradingAgent,
    SequentialIds,
    _read_events,
)
from tests.integration.test_graph_submission_quality_gate import (
    HostileReadOnlySemanticAgent,
    _seed_read_only_discovery,
)


pytestmark = pytest.mark.graph_qualification


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", "-q"], cwd=repo, check=True)
    (repo / "value.txt").write_text("accepted\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("value.txt filter=preparation\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "config", "filter.preparation.clean", "cat"], cwd=repo, check=True)
    return repo


def _checkouts(repo: Path) -> list[Path]:
    output = subprocess.check_output(["git", "worktree", "list", "--porcelain", "-z"], cwd=repo)
    prefix = b"worktree "
    paths = [
        Path(os.fsdecode(field[len(prefix) :])).resolve()
        for field in output.split(b"\0")
        if field.startswith(prefix)
    ]
    # Git lists the primary checkout first. The source itself may also be a
    # linked checkout, so exclude it independently before cleaning fixtures.
    return [
        path
        for path in paths[1:]
        if path != repo.resolve()
        and path.name == "snapshot"
        and path.parent.name.startswith("orchestrator-submission-gate-")
    ]


def _remove_known_checkout(repo: Path, checkout: Path) -> None:
    subprocess.run(["git", "worktree", "remove", "--force", str(checkout)], cwd=repo, check=True)
    shutil.rmtree(checkout.parent, ignore_errors=True)


def test_checkout_listing_ignores_prefixed_ancestors_and_other_worktrees(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "orchestrator-submission-gate-ancestor with space\nnewline"
    parent.mkdir()
    repo = _repo(parent)
    # The main checkout deliberately resembles a gate checkout by name too.
    main_checkout = parent / "snapshot"
    repo.rename(main_checkout)
    repo = main_checkout
    gate_root = parent / "orchestrator-submission-gate-test"
    other_root = parent / "unrelated"
    gate_root.mkdir()
    other_root.mkdir()
    gate_checkout = gate_root / "snapshot"
    other_checkout = other_root / "snapshot"
    added: list[Path] = []
    try:
        for checkout in (gate_checkout, other_checkout):
            subprocess.run(
                ["git", "worktree", "add", "--detach", "-q", str(checkout), "HEAD"],
                cwd=repo,
                check=True,
            )
            added.append(checkout)
        assert _checkouts(repo) == [gate_checkout.resolve()]
    finally:
        for checkout in added:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)], cwd=repo, check=True
            )


@pytest.mark.asyncio
async def test_failed_semantic_preparation_retains_checkout_and_reports_path(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    captured = snapshot(repo, "semantic snapshot")
    subprocess.run(
        ["git", "config", "filter.preparation.smudge", "sed s/accepted/changed/"],
        cwd=repo,
        check=True,
    )
    try:
        with pytest.raises(ProcessQuiescenceError, match="quiescence.*unconfirmed") as error:
            await prepare_read_only_execution_workspace(
                source_worktree=repo,
                snapshot_commit_sha=captured.commit_sha,
                snapshot_tree_sha=captured.tree_sha,
            )
        checkouts = _checkouts(repo)
        assert len(checkouts) == 1
        assert str(checkouts[0]) in str(error.value)
        assert (checkouts[0] / "value.txt").read_text(encoding="utf-8") == "changed\n"
    finally:
        # This fixture's sed process is synchronous and cannot leave children.
        for checkout in _checkouts(repo):
            _remove_known_checkout(repo, checkout)


@pytest.mark.asyncio
async def test_failed_semantic_cleanup_retains_checkout_and_reports_path(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    captured = snapshot(repo, "semantic snapshot")
    workspace = await prepare_read_only_execution_workspace(
        source_worktree=repo,
        snapshot_commit_sha=captured.commit_sha,
        snapshot_tree_sha=captured.tree_sha,
    )
    git_file = workspace.checkout / ".git"
    saved_git_file = git_file.read_bytes()
    git_file.unlink()
    try:
        with pytest.raises(ProcessQuiescenceError, match="cleanup.*unconfirmed") as error:
            await cleanup_read_only_execution_workspace(source_worktree=repo, workspace=workspace)
        assert workspace.checkout.exists()
        assert str(workspace.checkout.resolve()) in str(error.value)
        assert workspace.checkout.resolve() in _checkouts(repo)
    finally:
        if workspace.checkout.exists():
            git_file.write_bytes(saved_git_file)
            await cleanup_read_only_execution_workspace(source_worktree=repo, workspace=workspace)


@pytest.mark.asyncio
async def test_cancelled_semantic_preparation_retains_checkout_with_detached_child(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    captured = snapshot(repo, "semantic snapshot")
    entered = tmp_path / "filter-entered"
    release_filter = tmp_path / "release-filter"
    child_pid = tmp_path / "child-pid"
    release_child = tmp_path / "release-child"
    child_code = (
        "import os,time; os.setsid(); "
        f"open({str(child_pid)!r}, 'w').write(str(os.getpid()));\n"
        f"while not os.path.exists({str(release_child)!r}): time.sleep(.02)"
    )
    script = tmp_path / "smudge.sh"
    script.write_text(
        "#!/bin/sh\n"
        + shlex.join([sys.executable, "-c", child_code])
        + " </dev/null >/dev/null 2>&1 &\n"
        + f"while [ ! -s {shlex.quote(str(child_pid))} ]; do sleep .02; done\n"
        + f"touch {shlex.quote(str(entered))}\n"
        + f"while [ ! -e {shlex.quote(str(release_filter))} ]; do sleep .02; done\n"
        + "cat\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "config", "filter.preparation.smudge", f"/bin/sh {shlex.quote(str(script))}"],
        cwd=repo,
        check=True,
    )
    task = asyncio.create_task(
        prepare_read_only_execution_workspace(
            source_worktree=repo,
            snapshot_commit_sha=captured.commit_sha,
            snapshot_tree_sha=captured.tree_sha,
        )
    )
    try:
        async with asyncio.timeout(10):
            while not entered.exists():
                if task.done():
                    await task
                await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release_filter.touch()
        with pytest.raises(ProcessQuiescenceError, match="quiescence.*unconfirmed") as error:
            await asyncio.wait_for(task, timeout=10)
        checkouts = _checkouts(repo)
        assert len(checkouts) == 1
        assert str(checkouts[0]) in str(error.value)
        assert checkouts[0].exists()
        assert psutil.Process(int(child_pid.read_text())).is_running()
    finally:
        release_filter.touch()
        release_child.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if child_pid.exists():
            try:
                child = psutil.Process(int(child_pid.read_text()))
                await asyncio.to_thread(child.wait, 5)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                pass
        for checkout in _checkouts(repo):
            _remove_known_checkout(repo, checkout)


@pytest.mark.asyncio
async def test_semantic_preparation_failure_keeps_driver_lease_and_diagnostic(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    subprocess.run(
        ["git", "config", "filter.preparation.smudge", "sed s/accepted/changed/"],
        cwd=repo,
        check=True,
    )
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    async with sessions() as session:
        await seed_default_agents(session)
    clock = FixedClock()
    ids = SequentialIds()
    run_id = "semantic-preparation-unconfirmed"
    agent = HostileReadOnlySemanticAgent(block=False)
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.2)
    try:
        controller = await _seed_read_only_discovery(sessions, run_id=run_id, clock=clock, ids=ids)
        async with sessions() as session:
            session.add(
                RunModel(
                    id=run_id,
                    repo_name="semantic-preparation-repo",
                    status=RunStatus.ACTIVE.value,
                    source_branch="main",
                    created_at=clock.now(),
                    updated_at=clock.now(),
                )
            )
            await session.commit()
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            AgentFactory({"worker": agent, "verifier": GradingAgent("A")}),
            worktree_path=repo,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
            process_registry=registry,
        )
        dispatcher = OutboxDispatcher(sessions, executor, clock)
        await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {
                "lease_seconds": 60,
                "max_grants": 1,
                "base_snapshot_id": "baseline",
                "priorities": {"worker-discovery": 100},
            },
        )
        await dispatcher.dispatch_pending()
        with pytest.raises(ProcessQuiescenceError, match="quiescence.*unconfirmed"):
            await asyncio.wait_for(executor.wait_for_all(), timeout=15)
        events = await _read_events(sessions, run_id)
        assert project_graph_projection_snapshot(events).active_leases
        assert registry.has_run_owners(run_id)
        assert not agent.started.is_set()
        diagnostics = await _workflow_events(sessions, run_id)
        errors = [item["payload"] for item in diagnostics if item["event_type"] == "agent_error"]
        assert errors and "quiescence is unconfirmed" in errors[-1]["error_message"]
        semantic = [
            item["payload"]
            for item in diagnostics
            if item["event_type"] == "graph_semantic_workspace_observed"
        ]
        assert semantic[-1]["state"] == "workspace_preparing"
        assert semantic[-1]["operator_attention_required"] is True
        checkouts = _checkouts(repo)
        assert len(checkouts) == 1
        assert str(checkouts[0]) in errors[-1]["error_message"]
        assert Path(semantic[-1]["checkout"]).resolve() == checkouts[0]
    finally:
        # The fixture's exact sed filter is synchronous and cannot leave children.
        for checkout in _checkouts(repo):
            _remove_known_checkout(repo, checkout)
        await engine.dispose()
