"""Owned workspaces use a trusted location that survives TMPDIR changes."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import create_engine, create_session_factory
from orchestrator.graph import execution_attempts_view
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    OutboxDispatcher,
    ProcessQuiescenceError,
    SemanticWorkspaceOwnership,
)
from orchestrator.graph_runtime.gate_ownership import latest_gate_ownership
from orchestrator.graph_runtime.submission_gate import (
    SubmissionGateCommand,
    _prepare_owned_gate_workspace,
    prepare_read_only_execution_workspace,
)
from orchestrator.workflow.graph_driver import UuidIdGenerator
from tests.integration.test_graph_run_driver import AgentFactory
from tests.integration.test_graph_runner_e2e import FixedClock
from tests.integration.test_graph_semantic_checkout_restart import RUN_ID, semantic_receipts, setup
from tests.integration.test_graph_submission_quality_gate import HostileReadOnlySemanticAgent

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


class _WaitingSemantic(HostileReadOnlySemanticAgent):
    def __init__(self, marker: Path) -> None:
        super().__init__(block=True)
        self._marker = marker

    async def execute(self, context: Any, *args: Any, **kwargs: Any) -> Any:
        self._marker.write_text(context.working_dir, encoding="utf-8")
        return await super().execute(context, *args, **kwargs)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


async def _child(mode: str, root: Path, kind: str) -> None:
    engine = create_engine(root / "graph.db")
    sessions = create_session_factory(engine)
    clock = FixedClock()
    controller = GraphController(sessions, clock, UuidIdGenerator(), auto_dispatch=False)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        AgentFactory({"worker": _WaitingSemantic(root / "semantic-ready")}, []),
        worktree_path=root / "repo",
        artifact_store=FilesystemArtifactStore(root / "artifacts"),
    )
    try:
        if mode == "owner":
            await controller.handle_command(
                RUN_ID,
                await controller.current_position(RUN_ID),
                "schedule_tick",
                {
                    "lease_seconds": 3600,
                    "max_grants": 1,
                    "base_snapshot_id": "baseline",
                    "priorities": {"worker-discovery": 100},
                },
            )
            await OutboxDispatcher(sessions, executor, clock).dispatch_pending(run_id=RUN_ID)
            await executor.wait_for_all()
            raise AssertionError("semantic owner did not remain active")

        attempts = execution_attempts_view(await controller.read_projection(RUN_ID))
        attempt = next(value for value in attempts.values() if value.node_id == "worker-discovery")
        context = await executor._reattached_execution_context(RUN_ID, attempt)
        tree = _git(root / "repo", "rev-parse", "HEAD^{tree}")

        if mode == "semantic-other-create":
            other = SemanticWorkspaceOwnership(
                sessions,
                run_id="other-semantic-run",
                node_id=attempt.node_id,
                execution_id=attempt.execution_id,
                lease_id=attempt.lease_id,
                lease_generation=attempt.lease_generation,
                now=clock.now,
            )
            workspace = await prepare_read_only_execution_workspace(
                source_worktree=root / "repo",
                snapshot_commit_sha=_git(root / "repo", "rev-parse", "HEAD"),
                snapshot_tree_sha=tree,
                ownership=other,
            )
            (root / "other-semantic-ready").write_text(str(workspace.checkout), encoding="utf-8")
            return

        if mode == "gate-create":
            gate = executor._gate_ownership(
                context, phase="baseline", base_tree_sha=tree, candidate_tree_sha=None
            )
            workspace = await _prepare_owned_gate_workspace(
                source_worktree=root / "repo",
                commit_sha=_git(root / "repo", "rev-parse", "HEAD"),
                expected_tree_sha=tree,
                host_environment=None,
                ownership=gate,
                first_command=SubmissionGateCommand(
                    command="true", source="node_acceptance_commands"
                ),
            )
            (root / "gate-ready").write_text(str(workspace.checkout), encoding="utf-8")
            return

        if mode == "forge":
            forged_root = Path(os.environ["TMPDIR"]) / f"orchestrator-submission-gate-forged-{kind}"
            forged_root.mkdir()
            checkout = forged_root / "snapshot"
            _git(root / "repo", "worktree", "add", "--detach", str(checkout), "HEAD")
            (checkout / "keep.txt").write_text("do not remove\n", encoding="utf-8")
            if kind == "semantic":
                owner = SemanticWorkspaceOwnership(
                    sessions,
                    run_id=RUN_ID,
                    node_id=attempt.node_id,
                    execution_id=attempt.execution_id,
                    lease_id=attempt.lease_id,
                    lease_generation=attempt.lease_generation,
                    now=clock.now,
                )
                await owner.preparing(forged_root)
                await owner.ready()
            else:
                gate = executor._gate_ownership(
                    context, phase="baseline", base_tree_sha=tree, candidate_tree_sha=None
                )
                await gate.workspace_preparing(
                    command="true",
                    source="node_acceptance_commands",
                    timeout_seconds=1,
                    checkout=checkout,
                )
                await gate.workspace_ready()
            (root / "forged-ready").write_text(str(checkout), encoding="utf-8")
            return

        async def recover() -> None:
            if kind == "semantic":
                await executor.reconcile_semantic_workspaces(RUN_ID)
            else:
                await executor._settle_previous_gate(RUN_ID, attempt.execution_id)

        if mode == "recover":
            await recover()
        else:
            try:
                await recover()
            except ProcessQuiescenceError as exc:
                assert "workspace identity is invalid" in str(exc)
            else:
                raise AssertionError("forged workspace root was accepted")
    finally:
        await engine.dispose()


async def _start(root: Path, mode: str, kind: str, temporary: Path) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        sys.executable,
        str(Path(__file__).resolve()),
        mode,
        str(root),
        kind,
        cwd=Path.cwd(),
        env={
            **os.environ,
            "TMPDIR": str(temporary),
            "PYTHONPATH": os.pathsep.join((str(Path.cwd()), os.environ.get("PYTHONPATH", ""))),
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )


async def _finish(process: asyncio.subprocess.Process) -> None:
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 45)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, output.decode(errors="replace")


async def _exercise_owned_workspace_recovery(
    tmp_path: Path,
    kind: str,
) -> None:
    first_tmp, next_tmp = tmp_path / "first-temp", tmp_path / "next-temp"
    first_tmp.mkdir()
    next_tmp.mkdir()
    await setup(tmp_path)
    owner = await _start(tmp_path, "owner", kind, first_tmp)
    checkouts: list[Path] = []
    try:
        async with asyncio.timeout(45):
            while not (tmp_path / "semantic-ready").exists():
                if owner.returncode is not None:
                    output, _ = await owner.communicate()
                    raise AssertionError(output.decode(errors="replace"))
                await asyncio.sleep(0.02)
        semantic_checkout = Path((tmp_path / "semantic-ready").read_text())
        checkouts.append(semantic_checkout)
        owner.kill()
        await owner.wait()
        receipts = await semantic_receipts(tmp_path)
        assert receipts[-1]["state"] == "workspace_ready"
        if kind == "gate":
            await _finish(await _start(tmp_path, "gate-create", kind, first_tmp))
            target = Path((tmp_path / "gate-ready").read_text())
            checkouts.append(target)
        else:
            target = semantic_checkout
        assert target.is_dir()

        await _finish(await _start(tmp_path, "recover", kind, next_tmp))
        assert not target.exists()
        if kind == "semantic":
            assert (await semantic_receipts(tmp_path))[-1]["state"] == "workspace_settled"
        else:
            engine = create_engine(tmp_path / "graph.db")
            try:
                sessions = create_session_factory(engine)
                controller = GraphController(
                    sessions, FixedClock(), UuidIdGenerator(), auto_dispatch=False
                )
                attempt = next(
                    value
                    for value in execution_attempts_view(
                        await controller.read_projection(RUN_ID)
                    ).values()
                    if value.node_id == "worker-discovery"
                )
                latest = await latest_gate_ownership(
                    sessions, run_id=RUN_ID, execution_id=attempt.execution_id
                )
                assert latest is not None and latest[1].state == "workspace_settled"
            finally:
                await engine.dispose()

        await _finish(await _start(tmp_path, "forge", kind, next_tmp))
        forged = Path((tmp_path / "forged-ready").read_text())
        checkouts.append(forged)
        await _finish(await _start(tmp_path, "reject", kind, next_tmp))
        assert (forged / "keep.txt").read_text(encoding="utf-8") == "do not remove\n"
    finally:
        if owner.returncode is None:
            owner.kill()
            await owner.wait()
        for checkout in checkouts:
            if checkout.exists():
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(checkout)],
                    cwd=tmp_path / "repo",
                    capture_output=True,
                    check=False,
                )
                shutil.rmtree(checkout.parent, ignore_errors=True)


@pytest.mark.asyncio
async def test_semantic_workspace_recovers_across_tmpdir_and_rejects_forged_root(
    tmp_path: Path,
) -> None:
    await _exercise_owned_workspace_recovery(tmp_path, "semantic")


@pytest.mark.asyncio
async def test_gate_workspace_recovers_across_tmpdir_and_rejects_forged_root(
    tmp_path: Path,
) -> None:
    await _exercise_owned_workspace_recovery(tmp_path, "gate")


if __name__ == "__main__":
    asyncio.run(_child(sys.argv[1], Path(sys.argv[2]), sys.argv[3]))
