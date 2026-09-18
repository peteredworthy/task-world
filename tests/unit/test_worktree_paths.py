"""Tests for the public worktree path-containment boundary."""

from pathlib import Path

import pytest

from orchestrator.workflow import UnsafeWorktreePathError, resolve_worktree_path


def test_resolve_worktree_path_accepts_relative_path_inside_worktree(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    target = worktree / "docs" / "plan.md"
    target.parent.mkdir(parents=True)
    target.write_text("plan")

    assert resolve_worktree_path(worktree, "docs/plan.md") == target.resolve()


def test_resolve_worktree_path_rejects_absolute_path(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    with pytest.raises(UnsafeWorktreePathError, match="absolute paths"):
        resolve_worktree_path(worktree, tmp_path / "outside.md")


def test_resolve_worktree_path_rejects_parent_traversal(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    with pytest.raises(UnsafeWorktreePathError, match="parent traversal"):
        resolve_worktree_path(worktree, "docs/../../outside.md")


def test_resolve_worktree_path_rejects_symlink_escape(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("secret")
    (worktree / "linked.md").symlink_to(outside)

    with pytest.raises(UnsafeWorktreePathError, match="escapes the worktree"):
        resolve_worktree_path(worktree, "linked.md")


def test_resolve_worktree_path_accepts_symlink_that_stays_inside(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    actual = worktree / "actual.md"
    worktree.mkdir()
    actual.write_text("safe")
    (worktree / "linked.md").symlink_to(actual)

    assert resolve_worktree_path(worktree, "linked.md") == actual.resolve()
