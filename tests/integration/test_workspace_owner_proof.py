"""Recovery cannot remove another owner's or an unowned Git checkout."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from orchestrator.db import SqliteEventStore, create_engine, create_session_factory, init_db
from orchestrator.graph import execution_attempts_view
from orchestrator.graph_runtime import GraphController, SemanticWorkspaceOwnership
from orchestrator.graph_runtime.errors import WorktreeSettlementError
from orchestrator.graph_runtime.gate_ownership import GateOwnership, GateOwnershipEvidence
from orchestrator.graph_runtime.submission_gate import (
    SubmissionGateCommand,
    _cleanup_owned_gate_workspace,
    _prepare_owned_gate_workspace,
    cleanup_read_only_execution_workspace,
    prepare_read_only_execution_workspace,
)
from orchestrator.workflow import GraphSemanticWorkspaceObserved, GraphSubmissionGateAudited
from orchestrator.workflow.graph_driver import UuidIdGenerator
from tests.integration.test_graph_runner_e2e import FixedClock, _init_repo
from tests.integration.test_graph_semantic_checkout_restart import RUN_ID, setup
from tests.integration.test_workspace_tmpdir_restart import _finish, _git, _start

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


async def _refuse_foreign_workspace(tmp_path: Path, *, kind: str, other_owner: bool) -> None:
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
        semantic = Path((tmp_path / "semantic-ready").read_text())
        checkouts.append(semantic)
        owner.kill()
        await owner.wait()

        # Settle the genuine semantic workspace first so it cannot obscure
        # which owner protects the forged semantic target.
        if kind == "semantic":
            await _finish(await _start(tmp_path, "recover", "semantic", next_tmp))
        if other_owner and kind == "semantic":
            await _finish(await _start(tmp_path, "semantic-other-create", "semantic", first_tmp))
            target = Path((tmp_path / "other-semantic-ready").read_text())
        elif other_owner:
            await _finish(await _start(tmp_path, "gate-create", "gate", first_tmp))
            target = Path((tmp_path / "gate-ready").read_text())
        else:
            foreign_root = Path(
                tempfile.mkdtemp(
                    prefix="orchestrator-submission-gate-userdata-", dir=Path("/tmp").resolve()
                )
            )
            target = foreign_root / "snapshot"
            _git(tmp_path / "repo", "worktree", "add", "--detach", str(target), "HEAD")
        if target not in checkouts:
            checkouts.append(target)
        (target / "keep.txt").write_text("preserve this workspace\n", encoding="utf-8")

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
            if kind == "semantic":
                event = GraphSemanticWorkspaceObserved(
                    run_id=RUN_ID,
                    node_id=attempt.node_id,
                    execution_id=attempt.execution_id,
                    lease_id=attempt.lease_id,
                    lease_generation=attempt.lease_generation,
                    ownership_id="forged-semantic-owner",
                    state="workspace_ready",
                    workspace_root=str(target.parent),
                    checkout=str(target),
                )
            else:
                evidence = GateOwnershipEvidence(
                    ownership_id="forged-gate-owner",
                    phase="baseline",
                    state="workspace_ready",
                    command="true",
                    command_source="node_acceptance_commands",
                    timeout_seconds=1,
                    workspace_root=str(target.parent),
                    checkout=str(target),
                )
                event = GraphSubmissionGateAudited(
                    run_id=RUN_ID,
                    node_id=attempt.node_id,
                    execution_id=attempt.execution_id,
                    phase="gate_ownership",
                    base_snapshot_id=attempt.baseline_snapshot_id,
                    base_tree_sha="a" * 40,
                    status="workspace_ready",
                    report=evidence.model_dump(mode="json"),
                )
            async with sessions() as session:
                await SqliteEventStore(session).append(event)
                await session.commit()
        finally:
            await engine.dispose()

        await _finish(await _start(tmp_path, "reject", kind, next_tmp))
        assert (target / "keep.txt").read_text(encoding="utf-8") == "preserve this workspace\n"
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
async def test_semantic_recovery_rejects_foreign_matching_root(tmp_path: Path) -> None:
    await _refuse_foreign_workspace(tmp_path, kind="semantic", other_owner=False)


@pytest.mark.asyncio
async def test_gate_recovery_rejects_foreign_matching_root(tmp_path: Path) -> None:
    await _refuse_foreign_workspace(tmp_path, kind="gate", other_owner=False)


@pytest.mark.asyncio
async def test_semantic_recovery_rejects_another_owners_workspace(tmp_path: Path) -> None:
    await _refuse_foreign_workspace(tmp_path, kind="semantic", other_owner=True)


@pytest.mark.asyncio
async def test_gate_recovery_rejects_another_owners_workspace(tmp_path: Path) -> None:
    await _refuse_foreign_workspace(tmp_path, kind="gate", other_owner=True)


async def _refuse_unregistered_root_without_proof(tmp_path: Path, *, kind: str) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    commit = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    workspace_root: Path | None = None
    try:
        if kind == "semantic":
            semantic = SemanticWorkspaceOwnership(
                sessions,
                run_id="live",
                node_id="node",
                execution_id="execution",
                lease_id="lease",
                lease_generation=1,
                now=FixedClock().now,
            )
            workspace = await prepare_read_only_execution_workspace(
                source_worktree=repo,
                snapshot_commit_sha=commit,
                snapshot_tree_sha=tree,
                ownership=semantic,
            )
        else:

            async def write(evidence: GateOwnershipEvidence) -> None:
                async with sessions() as session:
                    await SqliteEventStore(session).append(
                        GraphSubmissionGateAudited(
                            run_id="live",
                            node_id="node",
                            execution_id="execution",
                            phase="gate_ownership",
                            base_snapshot_id="base",
                            base_tree_sha=tree,
                            status=evidence.state,
                            report=evidence.model_dump(mode="json"),
                        )
                    )
                    await session.commit()

            gate = GateOwnership(phase="baseline", write=write)
            workspace = await _prepare_owned_gate_workspace(
                source_worktree=repo,
                commit_sha=commit,
                expected_tree_sha=tree,
                host_environment=None,
                ownership=gate,
                first_command=SubmissionGateCommand(
                    command="true", source="node_acceptance_commands"
                ),
            )
        workspace_root = workspace.root
        _git(repo, "worktree", "remove", "--force", str(workspace.checkout))
        assert not workspace.checkout.exists()
        (workspace.root / "keep.txt").write_text("preserve root\n", encoding="utf-8")
        marker = workspace.root / ".task-world-workspace-owner"
        content = marker.read_bytes()
        marker.unlink()
        if kind == "semantic":
            replacement = tmp_path / "marker-target"
            replacement.write_bytes(content)
            marker.symlink_to(replacement)
            with pytest.raises(WorktreeSettlementError, match="workspace identity is invalid"):
                await cleanup_read_only_execution_workspace(
                    source_worktree=repo, workspace=workspace, ownership=semantic
                )
        else:
            with pytest.raises(WorktreeSettlementError, match="workspace identity is invalid"):
                await _cleanup_owned_gate_workspace(repo, workspace, gate)
        assert (workspace.root / "keep.txt").read_text(encoding="utf-8") == "preserve root\n"
    finally:
        if workspace_root is not None:
            shutil.rmtree(workspace_root, ignore_errors=True)
        await engine.dispose()


@pytest.mark.asyncio
async def test_semantic_cleanup_retains_unregistered_root_when_marker_is_symlink(
    tmp_path: Path,
) -> None:
    await _refuse_unregistered_root_without_proof(tmp_path, kind="semantic")


@pytest.mark.asyncio
async def test_gate_cleanup_retains_unregistered_root_when_marker_is_missing(
    tmp_path: Path,
) -> None:
    await _refuse_unregistered_root_without_proof(tmp_path, kind="gate")
