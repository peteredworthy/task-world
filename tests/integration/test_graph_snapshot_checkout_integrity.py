"""Real Git checkout preparation must not validate different source content."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import tempfile
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.git import snapshot
from orchestrator.graph_runtime import (
    ProcessQuiescenceError,
    enforce_submission_quality_gate,
)
from orchestrator.graph_runtime.check_execution import (
    CheckWorkspaceExecutionRequest,
    execute_check_workspace,
)
from orchestrator.graph_runtime.gate_ownership import (
    GateOwnership,
    GateOwnershipEvidence,
    gate_workspace_from_evidence,
)


pytestmark = pytest.mark.graph_qualification


def _repository(tmp_path: Path) -> tuple[Path, Any]:
    """A copy of one repository with one accepted snapshot."""
    accepted, captured = _accepted_repository()
    repo = shutil.copytree(accepted.name, tmp_path / "repo", symlinks=True)
    return repo, captured


@cache
def _accepted_repository() -> tuple[tempfile.TemporaryDirectory[str], Any]:
    directory = tempfile.TemporaryDirectory(prefix="orchestrator-accepted-repo-")
    repo = Path(directory.name)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "value.txt").write_text("accepted\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("value.txt filter=checkoutprobe\n", encoding="utf-8")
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
            "accepted",
        ],
        cwd=repo,
        check=True,
    )
    return directory, snapshot(repo, "accepted snapshot")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _request(
    repo: Path, captured: Any, command: str = "cat value.txt"
) -> CheckWorkspaceExecutionRequest:
    return CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation=command,
        command_text=command,
        shell=True,
        timeout_seconds=10,
        snapshot_id=captured.id,
        snapshot_ref=captured.ref,
        expected_commit_sha=captured.commit_sha,
    )


async def _gate(repo: Path, captured: Any, *, ownership: GateOwnership | None = None) -> Any:
    return await enforce_submission_quality_gate(
        run_id="checkout-integrity-run",
        node_id="checkout-integrity-node",
        execution_id="checkout-integrity-execution",
        lease_id="checkout-integrity-lease",
        lease_generation=1,
        base_snapshot_id=captured.id,
        base_tree_sha=captured.tree_sha,
        node_payload={"acceptance_commands": ["cat value.txt"]},
        dynamic_feature=None,
        worktree_path=repo,
        candidate_tree_sha=captured.tree_sha,
        snapshot_commit_sha=captured.commit_sha,
        ownership=ownership,
    )


async def _assert_checkout_hook_is_suppressed(tmp_path: Path, boundary: str) -> None:
    repo, captured = _repository(tmp_path)
    marker = tmp_path / "hook-ran"
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text(
        "#!/bin/sh\n"
        f"printf ran > {shlex.quote(str(marker))}\n"
        "printf 'hook-content\\n' > value.txt\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    # Positive control: the fixture is a real installed hook that changes an
    # ordinary Git checkout even though its HEAD still names the accepted tree.
    control = tmp_path / "control"
    _git(repo, "worktree", "add", "--detach", str(control), captured.commit_sha)
    assert marker.read_text(encoding="utf-8") == "ran"
    assert (control / "value.txt").read_text(encoding="utf-8") == "hook-content\n"
    assert _git(control, "rev-parse", "HEAD^{tree}") == captured.tree_sha
    _git(repo, "worktree", "remove", "--force", str(control))
    marker.unlink()
    original_config = _git(repo, "config", "--local", "--list")

    if boundary == "gate":
        result = await _gate(repo, captured)
        assert result.status == "passed"
        output = result.results[0].stdout_tail
    else:
        result = await execute_check_workspace(
            _request(repo, captured), FilesystemArtifactStore(tmp_path / "artifacts")
        )
        assert result.status == "passed"
        output = result.stdout_output

    assert output == "accepted\n"
    assert not marker.exists()
    assert _git(repo, "config", "--local", "--list") == original_config


@pytest.mark.asyncio
async def test_gate_checkout_hooks_cannot_change_the_snapshot(tmp_path: Path) -> None:
    await _assert_checkout_hook_is_suppressed(tmp_path, "gate")


@pytest.mark.asyncio
async def test_check_checkout_hooks_cannot_change_the_snapshot(tmp_path: Path) -> None:
    await _assert_checkout_hook_is_suppressed(tmp_path, "check")


async def _assert_checkout_drift_is_rejected(tmp_path: Path, boundary: str) -> None:
    repo, captured = _repository(tmp_path)
    # A real checkout filter is not a Git hook. Its clean filter reverses the
    # smudge, so a Git-normalized tree check alone misses the changed bytes.
    _git(repo, "config", "filter.checkoutprobe.smudge", "sed s/accepted/smudged/")
    _git(repo, "config", "filter.checkoutprobe.clean", "sed s/smudged/accepted/")
    observations: list[GateOwnershipEvidence] = []

    async def write(evidence: GateOwnershipEvidence) -> None:
        observations.append(evidence)

    if boundary == "gate":
        with pytest.raises(ProcessQuiescenceError, match="checkout.*accepted|accepted.*checkout"):
            await _gate(repo, captured, ownership=GateOwnership(phase="submission", write=write))
        assert observations[-1].state == "workspace_preparing"
        assert observations[-1].operator_attention_required is True
        assert not any(
            item.state in {"workspace_ready", "intent", "started"} for item in observations
        )
        root, checkout = gate_workspace_from_evidence(observations[-1])
    else:
        root = None
        with pytest.raises(
            ProcessQuiescenceError, match="checkout.*accepted|accepted.*checkout"
        ) as error:
            await execute_check_workspace(
                _request(repo, captured), FilesystemArtifactStore(tmp_path / "artifacts")
            )
        # A failed preparation is reported with its retained checkout because
        # arbitrary Git filters may have left detached children using it.
        worktrees = _git(repo, "worktree", "list", "--porcelain")
        checkouts = [
            Path(line.removeprefix("worktree "))
            for line in worktrees.splitlines()
            if "orchestrator-check-snapshot-" in line
        ]
        assert len(checkouts) == 1
        checkout = checkouts[0]
        assert str(checkout) in str(error.value)

    assert (checkout / "value.txt").read_text(encoding="utf-8") == "smudged\n"
    assert _git(checkout, "rev-parse", "HEAD^{tree}") == captured.tree_sha
    assert _git(checkout, "diff", "--exit-code", "--", "value.txt") == ""
    # The specific sed filter above has finished and cannot leave children;
    # production cannot infer that for arbitrary configured filters.
    _git(repo, "worktree", "remove", "--force", str(checkout))
    if root is not None:
        shutil.rmtree(root)


@pytest.mark.asyncio
async def test_gate_rejects_raw_checkout_drift_before_execution(tmp_path: Path) -> None:
    await _assert_checkout_drift_is_rejected(tmp_path, "gate")


@pytest.mark.asyncio
async def test_check_rejects_raw_checkout_drift_before_execution(tmp_path: Path) -> None:
    await _assert_checkout_drift_is_rejected(tmp_path, "check")


@pytest.mark.asyncio
async def test_gate_fences_checkout_when_filter_stderr_is_not_utf8(tmp_path: Path) -> None:
    repo, captured = _repository(tmp_path)
    script = tmp_path / "invalid-stderr.sh"
    script.write_text("#!/bin/sh\nprintf '\\377' >&2\nexit 1\n", encoding="utf-8")
    _git(repo, "config", "filter.checkoutprobe.smudge", f"/bin/sh {shlex.quote(str(script))}")
    _git(repo, "config", "filter.checkoutprobe.required", "true")
    observations: list[GateOwnershipEvidence] = []

    async def write(evidence: GateOwnershipEvidence) -> None:
        observations.append(evidence)

    try:
        with pytest.raises(ProcessQuiescenceError, match="quiescence.*unconfirmed") as error:
            await _gate(repo, captured, ownership=GateOwnership(phase="submission", write=write))
        assert observations[-1].state == "workspace_preparing"
        assert observations[-1].operator_attention_required
        assert "UnicodeDecodeError" in (observations[-1].reason or "")
        assert str(Path(observations[-1].checkout).resolve()) in str(error.value)
    finally:
        # This shell fixture exits synchronously and launches no descendants.
        if observations:
            root = Path(observations[-1].workspace_root)
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(root / "snapshot")],
                cwd=repo,
                check=False,
                capture_output=True,
            )
            shutil.rmtree(root, ignore_errors=True)


@pytest.mark.asyncio
async def test_bound_check_requires_the_accepted_commit_identity(tmp_path: Path) -> None:
    repo, captured = _repository(tmp_path)
    request = CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation="true",
        command_text="true",
        shell=True,
        timeout_seconds=5,
        snapshot_id=captured.id,
        snapshot_ref=captured.ref,
    )
    with pytest.raises(ValueError, match="commit identity"):
        await execute_check_workspace(request, FilesystemArtifactStore(tmp_path / "artifacts"))
    assert "orchestrator-check-snapshot-" not in _git(repo, "worktree", "list", "--porcelain")


async def _assert_bound_check_rejects_identity_mismatch(tmp_path: Path, mismatch: str) -> None:
    repo, captured = _repository(tmp_path)
    unrelated_ref = "refs/orchestrator/snapshots/unrelated"
    _git(repo, "update-ref", unrelated_ref, captured.commit_sha)
    request = CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation="true",
        command_text="true",
        shell=True,
        timeout_seconds=5,
        snapshot_id=captured.id,
        snapshot_ref=unrelated_ref if mismatch == "snapshot-ref" else captured.ref,
        expected_commit_sha=(
            _git(repo, "rev-parse", "HEAD") if mismatch == "commit" else captured.commit_sha
        ),
    )
    with pytest.raises(ValueError, match="snapshot.*(?:identity|commit|ref)"):
        await execute_check_workspace(request, FilesystemArtifactStore(tmp_path / "artifacts"))
    assert "orchestrator-check-snapshot-" not in _git(repo, "worktree", "list", "--porcelain")


@pytest.mark.asyncio
async def test_bound_check_rejects_an_unrelated_ref_before_checkout(tmp_path: Path) -> None:
    await _assert_bound_check_rejects_identity_mismatch(tmp_path, "snapshot-ref")


@pytest.mark.asyncio
async def test_bound_check_rejects_an_unrelated_commit_before_checkout(tmp_path: Path) -> None:
    await _assert_bound_check_rejects_identity_mismatch(tmp_path, "commit")


@pytest.mark.asyncio
async def test_check_does_not_report_success_when_locked_checkout_cannot_be_removed(
    tmp_path: Path,
) -> None:
    repo, captured = _repository(tmp_path)
    try:
        with pytest.raises(ProcessQuiescenceError, match="cleanup") as error:
            await execute_check_workspace(
                _request(repo, captured, "git worktree lock ."),
                FilesystemArtifactStore(tmp_path / "artifacts"),
            )
        listing = _git(repo, "worktree", "list", "--porcelain")
        checkouts = [
            Path(line.removeprefix("worktree "))
            for line in listing.splitlines()
            if "orchestrator-check-snapshot-" in line
        ]
        assert len(checkouts) == 1
        checkout = checkouts[0]
        assert checkout.exists()
        assert str(checkout) in str(error.value)
        assert "locked" in listing
    finally:
        listing = _git(repo, "worktree", "list", "--porcelain")
        for line in listing.splitlines():
            if "orchestrator-check-snapshot-" not in line:
                continue
            checkout = Path(line.removeprefix("worktree "))
            _git(repo, "worktree", "unlock", str(checkout))
            if checkout.exists():
                _git(repo, "worktree", "remove", "--force", str(checkout))
            else:
                _git(repo, "worktree", "prune", "--expire", "now")


@pytest.mark.asyncio
async def test_check_rejects_tracked_changes_from_npm_lifecycle_before_execution(
    tmp_path: Path,
) -> None:
    repo, _captured = _repository(tmp_path)
    package = {
        "name": "local-check-fixture",
        "version": "1.0.0",
        "scripts": {
            "postinstall": "node -e \"require('fs').mkdirSync('node_modules', {recursive:true}); require('fs').writeFileSync('node_modules/generated', 'cache'); require('fs').writeFileSync('value.txt', 'installer-change\\n')\""
        },
    }
    lock = {
        "name": "local-check-fixture",
        "version": "1.0.0",
        "lockfileVersion": 3,
        "requires": True,
        "packages": {"": {"name": "local-check-fixture", "version": "1.0.0"}},
    }
    (repo / "package.json").write_text(json.dumps(package), encoding="utf-8")
    (repo / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "npm")
    captured = snapshot(repo, "npm snapshot")
    try:
        with pytest.raises(
            ProcessQuiescenceError, match="snapshot.*(?:changed|drift|differ)"
        ) as error:
            await execute_check_workspace(
                _request(repo, captured, "npm --version"),
                FilesystemArtifactStore(tmp_path / "artifacts"),
            )
        listing = _git(repo, "worktree", "list", "--porcelain")
        checkouts = [
            Path(line.removeprefix("worktree "))
            for line in listing.splitlines()
            if "orchestrator-check-snapshot-" in line
        ]
        assert len(checkouts) == 1
        assert str(checkouts[0]) in str(error.value)
        assert (checkouts[0] / "value.txt").read_text(encoding="utf-8") == "installer-change\n"
    finally:
        listing = _git(repo, "worktree", "list", "--porcelain")
        for line in listing.splitlines():
            if "orchestrator-check-snapshot-" in line:
                _git(repo, "worktree", "remove", "--force", line.removeprefix("worktree "))
