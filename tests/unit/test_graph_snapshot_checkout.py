"""Prepared checkout verification uses accepted Git objects and real files."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

import pytest

from orchestrator.git import snapshot
from orchestrator.graph_runtime.snapshot_checkout import (
    SnapshotCheckoutError,
    verify_snapshot_checkout,
)


def _repository(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "value.txt").write_text("accepted\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("value.txt filter=observation\n", encoding="utf-8")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    executable = repo / "executable"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    (repo / "link").symlink_to("value.txt")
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
    captured = snapshot(repo, "checkout verification")
    return repo, captured.commit_sha, captured.tree_sha


def test_verification_accepts_raw_files_modes_symlink_and_ignored_extra(tmp_path: Path) -> None:
    repo, commit, tree = _repository(tmp_path)
    (repo / "ignored.txt").write_text("outside the comparison", encoding="utf-8")
    verify_snapshot_checkout(repo, expected_commit_sha=commit, expected_tree_sha=tree)


def test_verification_rejects_an_ordinary_untracked_file(tmp_path: Path) -> None:
    repo, commit, tree = _repository(tmp_path)
    (repo / "unexpected.txt").write_text("not accepted", encoding="utf-8")
    with pytest.raises(SnapshotCheckoutError, match="untracked"):
        verify_snapshot_checkout(repo, expected_commit_sha=commit, expected_tree_sha=tree)


def test_verification_allows_only_declared_generated_dependency_roots(tmp_path: Path) -> None:
    repo, commit, tree = _repository(tmp_path)
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "generated.js").write_text("generated", encoding="utf-8")
    verify_snapshot_checkout(
        repo,
        expected_commit_sha=commit,
        expected_tree_sha=tree,
        allowed_generated_roots=("node_modules",),
    )
    (repo / "unexpected.txt").write_text("unexpected", encoding="utf-8")
    with pytest.raises(SnapshotCheckoutError, match="untracked"):
        verify_snapshot_checkout(
            repo,
            expected_commit_sha=commit,
            expected_tree_sha=tree,
            allowed_generated_roots=("node_modules",),
        )


def test_verification_rejects_changed_executable_mode_and_symlink_target(tmp_path: Path) -> None:
    repo, commit, tree = _repository(tmp_path)
    executable = repo / "executable"
    executable.chmod(0o644)
    with pytest.raises(SnapshotCheckoutError, match="file mode"):
        verify_snapshot_checkout(repo, expected_commit_sha=commit, expected_tree_sha=tree)
    executable.chmod(0o755)
    link = repo / "link"
    link.unlink()
    link.symlink_to("different-target")
    with pytest.raises(SnapshotCheckoutError, match="file bytes"):
        verify_snapshot_checkout(repo, expected_commit_sha=commit, expected_tree_sha=tree)


def test_verification_ignores_git_replacement_objects(tmp_path: Path) -> None:
    repo, commit, tree = _repository(tmp_path)
    (repo / "value.txt").write_text("replacement\n", encoding="utf-8")
    subprocess.run(["git", "add", "value.txt"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "replacement",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "replace", commit, "HEAD"], cwd=repo, check=True)
    replacement_tree = subprocess.check_output(
        ["git", "rev-parse", f"{commit}^{{tree}}"], cwd=repo, text=True
    ).strip()
    assert replacement_tree != tree
    (repo / "value.txt").write_text("accepted\n", encoding="utf-8")
    verify_snapshot_checkout(repo, expected_commit_sha=commit, expected_tree_sha=tree)


def test_verification_does_not_run_configured_clean_filters(tmp_path: Path) -> None:
    repo, commit, tree = _repository(tmp_path)
    marker = tmp_path / "clean-filter-ran"
    clean = tmp_path / "clean.sh"
    clean.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\ncat\n", encoding="utf-8")
    subprocess.run(
        ["git", "config", "filter.observation.clean", f"/bin/sh {shlex.quote(str(clean))}"],
        cwd=repo,
        check=True,
    )
    verify_snapshot_checkout(repo, expected_commit_sha=commit, expected_tree_sha=tree)
    assert not marker.exists()


def test_verification_does_not_run_configured_fsmonitor(tmp_path: Path) -> None:
    repo, commit, tree = _repository(tmp_path)
    marker = tmp_path / "fsmonitor-ran"
    monitor = tmp_path / "fsmonitor.sh"
    monitor.write_text(
        f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\nprintf 'token\\0'\n", encoding="utf-8"
    )
    monitor.chmod(0o755)
    subprocess.run(["git", "config", "core.fsmonitor", str(monitor)], cwd=repo, check=True)
    verify_snapshot_checkout(repo, expected_commit_sha=commit, expected_tree_sha=tree)
    assert not marker.exists()
