"""Gate workspace failures and restarts retain exact physical ownership."""

from __future__ import annotations

import asyncio
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import project_graph_projection_snapshot
from orchestrator.graph_runtime import (
    ProcessQuiescenceError,
    RunnerOwnedProcessRegistry,
    SubmissionQualityGateError,
)
from orchestrator.graph_runtime.gate_ownership import (
    GateOwnership,
    GateOwnershipEvidence,
    latest_gate_ownership,
)
from orchestrator.graph_runtime.owned_workspace_paths import create_owned_workspace_root
from orchestrator.graph_runtime.submission_gate import (
    ReadOnlyExecutionWorkspace,
    _cleanup_owned_gate_workspace,
    capture_submission_gate_baseline,
)
from tests.integration.test_graph_run_driver import (
    FixedClock,
    GradingAgent,
    SequentialIds,
    SubmitAgent,
    _create_graph_run,
    _events,
    _init_repo,
    _routine,
    _shared_driver,
)

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


async def test_failed_git_checkout_keeps_unconfirmed_workspace_fenced(tmp_path: Path) -> None:
    """A failed checkout filter does not prove detached descendants have exited."""
    source = tmp_path / "source"
    _init_repo(source)
    config = source / ".task-world" / "config.yaml"
    config.parent.mkdir()
    config.write_text('test_command: "true"\n')
    (source / ".gitattributes").write_text("README.md filter=preparation\n")
    subprocess.run(
        ["git", "add", ".task-world/config.yaml", ".gitattributes"], cwd=source, check=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "gate",
        ],
        cwd=source,
        check=True,
        capture_output=True,
    )
    worktree = tmp_path / "run-worktree"
    subprocess.run(
        ["git", "worktree", "add", "-b", "run", str(worktree)],
        cwd=source,
        check=True,
        capture_output=True,
    )
    filter_marker = tmp_path / "filter-failed"
    filter_script = tmp_path / "failed-smudge.sh"
    filter_script.write_text(
        "#!/bin/sh\n"
        f"if [ ! -e {shlex.quote(str(filter_marker))} ]; then\n"
        f"  touch {shlex.quote(str(filter_marker))}\n"
        "  printf 'checkout filter failed\\n' >&2\n"
        "  exit 1\n"
        "fi\ncat\n"
    )
    subprocess.run(
        [
            "git",
            "config",
            "filter.preparation.smudge",
            f"/bin/sh {shlex.quote(str(filter_script))}",
        ],
        cwd=source,
        check=True,
    )
    subprocess.run(["git", "config", "filter.preparation.required", "true"], cwd=source, check=True)
    subprocess.run(["git", "config", "filter.preparation.clean", "cat"], cwd=source, check=True)
    engine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    run_id = "failed-gate-checkout"
    await _create_graph_run(sessions, _routine(), run_id=run_id, repo=worktree)
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.2)
    driver = _shared_driver(
        sessions,
        repo=worktree,
        agents={"worker": SubmitAgent(), "verifier": GradingAgent("pass")},
        dispatch_order=[],
        clock=FixedClock(),
        ids=SequentialIds(),
        process_registry=registry,
    )
    scratch_root: Path | None = None
    try:
        with pytest.raises(ProcessQuiescenceError, match="quiescence is unconfirmed"):
            await asyncio.wait_for(driver.run(run_id), timeout=25)
        events = await _events(sessions, run_id)
        execution_id = next(
            str(item.payload["execution_id"])
            for item in reversed(events)
            if item.event_type == "runner_baseline_recorded"
        )
        latest = await latest_gate_ownership(sessions, run_id=run_id, execution_id=execution_id)
        assert latest is not None
        assert latest[1].state == "workspace_preparing"
        assert latest[1].operator_attention_required is True
        assert "checkout filter failed" in (latest[1].reason or "")
        scratch_root = Path(latest[1].workspace_root)
        assert scratch_root.exists()
        assert not any(item.event_type == "runner_recovery_completed" for item in events)
        assert not any(item.event_type == "agent_died" for item in events)
        assert project_graph_projection_snapshot(events).active_leases
        assert registry.has_run_owners(run_id)
    finally:
        if scratch_root is not None:
            # This test's exact filter is known to exit without children. The
            # product cannot infer that property for arbitrary filters.
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(scratch_root / "snapshot")],
                cwd=source,
                check=False,
                capture_output=True,
            )
            shutil.rmtree(scratch_root, ignore_errors=True)
        await engine.dispose()


async def test_invalid_gate_snapshot_tree_cleans_and_settles_workspace(tmp_path: Path) -> None:
    """Failure before worktree creation must still clean the reserved directory."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    observations: list[GateOwnershipEvidence] = []

    async def write(evidence: GateOwnershipEvidence) -> None:
        observations.append(evidence)

    ownership = GateOwnership(phase="baseline", write=write)
    with pytest.raises(SubmissionQualityGateError, match="does not match"):
        await capture_submission_gate_baseline(
            run_id="run-invalid-tree",
            node_id="worker-invalid-tree",
            execution_id="exec-invalid-tree",
            lease_id="lease-invalid-tree",
            lease_generation=1,
            base_snapshot_id="base-invalid-tree",
            base_tree_sha="0" * 40,
            node_payload={"acceptance_commands": ["true"]},
            dynamic_feature=None,
            worktree_path=repo,
            snapshot_commit_sha=commit,
            ownership=ownership,
        )
    assert observations[-1].state == "workspace_settled"
    assert observations[-1].operator_attention_required is False
    assert not Path(observations[-1].workspace_root).exists()


async def test_invalid_repository_settles_before_any_worktree_command(tmp_path: Path) -> None:
    """A failed read-only Git check cannot have launched a checkout hook."""
    missing_repository = tmp_path / "not-a-repository"
    missing_repository.mkdir()
    observations: list[GateOwnershipEvidence] = []

    async def write(evidence: GateOwnershipEvidence) -> None:
        observations.append(evidence)

    with pytest.raises(SubmissionQualityGateError, match="snapshot Git operation failed"):
        await capture_submission_gate_baseline(
            run_id="run-cleanup-unconfirmed",
            node_id="worker-cleanup-unconfirmed",
            execution_id="exec-cleanup-unconfirmed",
            lease_id="lease-cleanup-unconfirmed",
            lease_generation=1,
            base_snapshot_id="base-cleanup-unconfirmed",
            base_tree_sha="0" * 40,
            node_payload={"acceptance_commands": ["true"]},
            dynamic_feature=None,
            worktree_path=missing_repository,
            snapshot_commit_sha="1" * 40,
            ownership=GateOwnership(phase="baseline", write=write),
        )
    assert observations[-1].state == "workspace_settled"
    assert observations[-1].operator_attention_required is False
    assert not Path(observations[-1].workspace_root).exists()


async def test_failed_cleanup_records_operator_attention_without_settlement(tmp_path: Path) -> None:
    """An uninspectable Git registration remains reserved with its cause."""
    source = tmp_path / "not-a-repository"
    source.mkdir()
    observations: list[GateOwnershipEvidence] = []

    async def write(evidence: GateOwnershipEvidence) -> None:
        observations.append(evidence)

    ownership = GateOwnership(phase="baseline", write=write)
    ownership_id = ownership.new_ownership_id()
    root = create_owned_workspace_root(ownership_id, kind="gate")
    workspace = ReadOnlyExecutionWorkspace(root=root, checkout=root / "snapshot", environment={})
    try:
        await ownership.workspace_preparing(
            command="true",
            source="node_acceptance_commands",
            timeout_seconds=1,
            checkout=workspace.checkout,
            ownership_id=ownership_id,
        )
        await ownership.workspace_ready()
        with pytest.raises(SubmissionQualityGateError, match="could not verify workspace cleanup"):
            await _cleanup_owned_gate_workspace(source, workspace, ownership)
        assert observations[-1].state == "workspace_cleanup"
        assert observations[-1].operator_attention_required is True
        assert "could not verify workspace cleanup" in (observations[-1].reason or "")
        assert root.exists()
    finally:
        shutil.rmtree(root, ignore_errors=True)
