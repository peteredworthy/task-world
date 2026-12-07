"""An audit comparison starts from the accepted tree, not the run branch HEAD."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from orchestrator.git import (
    SnapshotPathLimitError,
    WorktreeError,
    prepare_snapshot,
    publish_snapshot,
    verify_snapshot_ref,
    worktree_tree_against_snapshot,
)


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def accepted_tree(tmp_path: Path) -> tuple[Path, str, str]:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    (tmp_path / ".gitignore").write_text(
        "ignored-output.txt\nnoise.log\n.venv/\n.claude/\n.worktree-manifest.json\n"
    )
    (tmp_path / "README.md").write_text("original\n")
    (tmp_path / "mixed").mkdir()
    (tmp_path / "mixed" / "source.py").write_text("version = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "initial")
    (tmp_path / "README.md").write_text("accepted candidate\n")
    (tmp_path / "candidate.txt").write_text("new accepted file\n")
    (tmp_path / "literal[part]*.txt").write_text("literal pathspec\n")
    (tmp_path / "ignored-output.txt").write_text("accepted ignored file\n")
    (tmp_path / "mixed" / "source.py").write_text("version = 2\n")
    (tmp_path / "mixed" / "cache.bin").write_text("transient cache\n")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "cache").write_text("dependency cache\n")
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.local.json").write_text("{}\n")
    (tmp_path / ".worktree-manifest.json").write_text("{}\n")
    snapshot = prepare_snapshot(
        tmp_path,
        "accepted candidate",
        snapshot_id="accepted-snapshot",
        force_include_paths=["ignored-output.txt"],
        exclude_untracked_cache_paths=["mixed", ".venv"],
    )
    publish_snapshot(tmp_path, snapshot)
    return tmp_path, snapshot.commit_sha, snapshot.tree_sha


def _compare(path: Path, commit_sha: str) -> str:
    return worktree_tree_against_snapshot(
        path,
        expected_commit_sha=commit_sha,
        exclude_untracked_cache_paths=["mixed", ".venv"],
    )


def test_accepted_dirty_tree_keeps_ignored_file_and_real_index(
    accepted_tree: tuple[Path, str, str],
) -> None:
    path, commit_sha, tree_sha = accepted_tree
    index_before = (path / ".git" / "index").read_bytes()
    head_before = _git(path, "rev-parse", "HEAD")
    refs_before = _git(path, "for-each-ref", "--format=%(refname) %(objectname)")
    assert _git(path, "rev-parse", "HEAD^{tree}") != tree_sha

    assert _compare(path, commit_sha) == tree_sha

    assert (path / ".git" / "index").read_bytes() == index_before
    assert _git(path, "rev-parse", "HEAD") == head_before
    assert _git(path, "for-each-ref", "--format=%(refname) %(objectname)") == refs_before


@pytest.mark.parametrize(
    "relative_path, replacement",
    [
        ("README.md", "changed after acceptance\n"),
        ("ignored-output.txt", "changed ignored output\n"),
        ("ignored-output.txt", None),
        ("mixed/source.py", "version = 3\n"),
        ("candidate.txt", None),
        ("new-source.txt", "unexpected non-ignored file\n"),
        ("new[part]*.txt", "unexpected literal-path source\n"),
    ],
)
def test_source_drift_changes_the_observed_tree(
    accepted_tree: tuple[Path, str, str], relative_path: str, replacement: str | None
) -> None:
    path, commit_sha, tree_sha = accepted_tree
    target = path / relative_path
    if replacement is None:
        target.unlink()
    else:
        target.write_text(replacement)

    assert _compare(path, commit_sha) != tree_sha


def test_unaccepted_ignored_files_caches_and_server_metadata_are_excluded(
    accepted_tree: tuple[Path, str, str],
) -> None:
    path, commit_sha, tree_sha = accepted_tree
    (path / "noise.log").write_text("ignored by candidate policy\n")
    (path / ".venv" / "cache").write_text("changed cache\n")
    (path / "mixed" / "cache.bin").write_text("changed cache\n")
    (path / ".claude" / "settings.local.json").write_text('{"other": true}\n')
    (path / ".worktree-manifest.json").write_text('{"other": true}\n')

    assert _compare(path, commit_sha) == tree_sha


def test_server_metadata_is_compared_when_the_accepted_tree_contains_it(
    accepted_tree: tuple[Path, str, str],
) -> None:
    path, _, _ = accepted_tree
    snapshot = prepare_snapshot(
        path,
        "accepted metadata",
        snapshot_id="accepted-with-metadata",
        force_include_paths=["ignored-output.txt", ".claude/settings.local.json"],
        exclude_untracked_cache_paths=["mixed", ".venv"],
    )
    assert _compare(path, snapshot.commit_sha) == snapshot.tree_sha
    (path / ".claude" / "settings.local.json").write_text('{"drift": true}\n')

    assert _compare(path, snapshot.commit_sha) != snapshot.tree_sha


def test_untracked_path_limits_fail_closed(accepted_tree: tuple[Path, str, str]) -> None:
    path, commit_sha, _ = accepted_tree
    (path / "extra-one.txt").write_text("one\n")
    (path / "extra-two.txt").write_text("two\n")
    with pytest.raises(SnapshotPathLimitError, match="items"):
        worktree_tree_against_snapshot(
            path,
            expected_commit_sha=commit_sha,
            exclude_untracked_cache_paths=["mixed", ".venv"],
            max_untracked_items=1,
        )


def test_sparse_checkout_missing_accepted_file_is_not_a_match(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")
    (tmp_path / "README.md").write_text("present\n")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "source.txt").write_text("must exist\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "initial")
    commit_sha = _git(tmp_path, "rev-parse", "HEAD")
    tree_sha = _git(tmp_path, "rev-parse", "HEAD^{tree}")
    _git(tmp_path, "sparse-checkout", "init", "--no-cone")
    _git(tmp_path, "sparse-checkout", "set", "--no-cone", "/README.md")
    assert not (tmp_path / "nested" / "source.txt").exists()

    assert worktree_tree_against_snapshot(tmp_path, expected_commit_sha=commit_sha) != tree_sha


@pytest.mark.parametrize("state", ["clean", "dirty", "missing"])
def test_submodule_source_is_rejected_without_a_verified_tree_contract(
    tmp_path: Path, state: str
) -> None:
    child = tmp_path / "child"
    child.mkdir()
    _git(child, "init", "-q")
    _git(child, "config", "user.name", "Test")
    _git(child, "config", "user.email", "test@example.com")
    (child / "source.txt").write_text("accepted child\n")
    _git(child, "add", "-A")
    _git(child, "commit", "-qm", "child")
    parent = tmp_path / "parent"
    parent.mkdir()
    _git(parent, "init", "-q")
    _git(parent, "config", "user.name", "Test")
    _git(parent, "config", "user.email", "test@example.com")
    _git(parent, "-c", "protocol.file.allow=always", "submodule", "add", str(child), "nested")
    _git(parent, "commit", "-qm", "parent")
    accepted = _git(parent, "rev-parse", "HEAD")
    if state == "dirty":
        (parent / "nested" / "source.txt").write_text("changed child\n")
    elif state == "missing":
        _git(parent, "submodule", "deinit", "-f", "--", "nested")

    with pytest.raises(WorktreeError, match="submodule"):
        worktree_tree_against_snapshot(parent, expected_commit_sha=accepted)


def test_replacement_objects_cannot_change_verified_snapshot_identity(
    accepted_tree: tuple[Path, str, str],
) -> None:
    path, commit_sha, tree_sha = accepted_tree
    (path / "README.md").write_text("replacement object content\n")
    replacement = prepare_snapshot(
        path,
        "replacement",
        snapshot_id="replacement-snapshot",
        force_include_paths=["ignored-output.txt"],
        exclude_untracked_cache_paths=["mixed", ".venv"],
    )
    _git(path, "replace", commit_sha, replacement.commit_sha)
    (path / "README.md").write_text("accepted candidate\n")

    verified = verify_snapshot_ref(
        path,
        "accepted-snapshot",
        expected_ref="refs/orchestrator/snapshots/accepted-snapshot",
        expected_commit_sha=commit_sha,
        expected_tree_sha=tree_sha,
    )
    assert verified.tree_sha == tree_sha
    assert _compare(path, commit_sha) == tree_sha
