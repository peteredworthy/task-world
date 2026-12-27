"""Sparse checkout must not hide what is on disk, nor turn left-out files into deletions."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from orchestrator.git import (
    SnapshotIndexCache,
    commit_uncommitted_changes_or_raise,
    prepare_snapshot,
    snapshot,
    worktree_tree,
    worktree_tree_against_snapshot,
)
from orchestrator.git.sparse_checkout import without_sparse_checkout
from orchestrator.graph import FileStatePolicy
from orchestrator.graph_runtime.dispatch import _capture_runner_boundary
from tests.git_repositories import GIT_BIN, GIT_ENV, git, start_repo


def _git(repo: Path, *args: str) -> str:
    return git(list(args), cwd=repo)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    (path / "src").mkdir(parents=True)
    (path / "out").mkdir()
    start_repo(path)
    # These rules make the stored form of src/x.txt differ from its bytes on disk.
    (path / ".gitattributes").write_text("*.txt text eol=crlf\n")
    (path / ".gitignore").write_text("*.log\n")
    (path / "src" / "x.txt").write_bytes(b"x\r\ny\r\n")
    (path / "out" / "b.txt").write_bytes(b"old\r\n")
    (path / "out" / "c.txt").write_bytes(b"kept\r\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "files")
    return path


def _turn_on_config_only(repo: Path) -> None:
    """Set what an agent can set by hand. Every file stays on disk."""
    _git(repo, "config", "core.sparseCheckout", "true")
    patterns = repo / _git(repo, "rev-parse", "--git-path", "info/sparse-checkout")
    patterns.parent.mkdir(exist_ok=True)
    patterns.write_text("/src/\n")


def _check_out_sparsely(repo: Path) -> None:
    """Take everything but src/ off the disk, the root attributes and ignore rules included."""
    _git(repo, "sparse-checkout", "set", "--no-cone", "/src/")
    assert [item.name for item in repo.iterdir() if item.name != ".git"] == ["src"]


def _check_out_sparsely_with_a_sparse_index(repo: Path) -> None:
    _git(repo, "sparse-checkout", "set", "--cone", "--sparse-index", "src")
    assert not (repo / "out").exists()


def _fresh(repo: Path) -> str:
    return prepare_snapshot(repo, "capture", snapshot_id="a" * 32).tree_sha


def _kept(repo: Path) -> str:
    """Capture with an index cache that already holds this worktree, where it can."""
    cache = SnapshotIndexCache(min_index_bytes=0)
    prepare_snapshot(repo, "earlier", snapshot_id="b" * 32, index_cache=cache)
    return prepare_snapshot(repo, "capture", snapshot_id="a" * 32, index_cache=cache).tree_sha


def _published(repo: Path) -> str:
    return snapshot(repo, "capture").tree_sha


def _audited(repo: Path) -> str:
    head = _git(repo, "rev-parse", "HEAD")
    return worktree_tree_against_snapshot(repo, expected_commit_sha=head)


BUILDERS = [_fresh, _kept, _published, worktree_tree]


def _edit(repo: Path) -> None:
    (repo / "out").mkdir(exist_ok=True)
    (repo / "out" / "b.txt").write_bytes(b"new\r\n")


def _delete(repo: Path) -> None:
    (repo / "out" / "b.txt").unlink()


def _add(repo: Path) -> None:
    (repo / "out").mkdir(exist_ok=True)
    (repo / "out" / "added.txt").write_bytes(b"added\r\n")


def _changes(repo: Path, tree: str) -> list[str]:
    return _git(repo, "diff-tree", "-r", "--no-renames", "--name-status", "HEAD", tree).splitlines()


@pytest.mark.parametrize("build", [*BUILDERS, _audited])
@pytest.mark.parametrize(
    ("change", "expected"),
    [(_edit, "M\tout/b.txt"), (_delete, "D\tout/b.txt"), (_add, "A\tout/added.txt")],
)
def test_sparse_config_cannot_hide_a_change(
    repo: Path, build: Callable[[Path], str], change: Callable[[Path], None], expected: str
) -> None:
    _turn_on_config_only(repo)
    change(repo)

    tree = build(repo)

    assert _changes(repo, tree) == [expected]
    if change is _edit:
        assert _git(repo, "show", f"{tree}:out/b.txt") == "new"


def test_kept_index_is_reused_under_sparse_config_and_sees_the_edit(repo: Path) -> None:
    _turn_on_config_only(repo)
    cache = SnapshotIndexCache(min_index_bytes=0)
    prepare_snapshot(repo, "earlier", snapshot_id="b" * 32, index_cache=cache)
    _edit(repo)

    tree = prepare_snapshot(repo, "later", snapshot_id="a" * 32, index_cache=cache).tree_sha

    assert cache.reuses == 1
    assert tree == _fresh(repo)
    assert _git(repo, "show", f"{tree}:out/b.txt") == "new"


@pytest.mark.parametrize("keep_index", [False, True])
def test_boundary_entries_and_tree_agree_on_an_edit_outside_the_patterns(
    repo: Path, keep_index: bool
) -> None:
    cache = SnapshotIndexCache(min_index_bytes=0) if keep_index else None
    _turn_on_config_only(repo)
    policy = FileStatePolicy()
    baseline = _capture_runner_boundary(
        repo, policy, "baseline", snapshot_id="c" * 32, snapshot_indexes=cache
    )
    _edit(repo)

    capture = _capture_runner_boundary(
        repo, policy, "submission", snapshot_id="d" * 32, snapshot_indexes=cache
    )

    assert baseline.entries == []
    assert [entry["path"] for entry in capture.entries] == ["out/b.txt"]
    assert _git(repo, "show", f"{capture.snapshot.tree_sha}:out/b.txt") == "new"


@pytest.mark.parametrize("build", [_fresh, _published])
def test_excluded_path_outside_the_patterns_is_left_out_of_the_snapshot(
    repo: Path, build: Callable[[Path], str]
) -> None:
    """Git reports success but keeps such a path while sparse checkout is on."""
    _turn_on_config_only(repo)

    if build is _fresh:
        tree = prepare_snapshot(
            repo, "capture", snapshot_id="a" * 32, exclude_paths=["out/b.txt"]
        ).tree_sha
    else:
        tree = snapshot(repo, "capture", exclude_paths=["out/b.txt"]).tree_sha

    assert _changes(repo, tree) == ["D\tout/b.txt"]


@pytest.mark.parametrize("build", BUILDERS)
@pytest.mark.parametrize(
    "check_out", [_check_out_sparsely, _check_out_sparsely_with_a_sparse_index]
)
def test_files_a_sparse_checkout_left_out_are_not_deletions(
    repo: Path, build: Callable[[Path], str], check_out: Callable[[Path], None]
) -> None:
    """The present file is also stored as before, though its rules may be off the disk."""
    check_out(repo)

    assert build(repo) == _git(repo, "rev-parse", "HEAD^{tree}")


@pytest.mark.parametrize("build", BUILDERS)
@pytest.mark.parametrize(
    "check_out", [_check_out_sparsely, _check_out_sparsely_with_a_sparse_index]
)
@pytest.mark.parametrize(
    ("change", "expected"), [(_edit, "M\tout/b.txt"), (_add, "A\tout/added.txt")]
)
def test_file_written_outside_a_sparse_checkout_is_captured(
    repo: Path,
    build: Callable[[Path], str],
    check_out: Callable[[Path], None],
    change: Callable[[Path], None],
    expected: str,
) -> None:
    check_out(repo)
    change(repo)

    assert _changes(repo, build(repo)) == [expected]


@pytest.mark.parametrize("build", BUILDERS)
def test_deletion_inside_a_sparse_checkout_is_recorded(
    repo: Path, build: Callable[[Path], str]
) -> None:
    _check_out_sparsely(repo)
    (repo / "src" / "x.txt").unlink()

    assert _changes(repo, build(repo)) == ["D\tsrc/x.txt"]


@pytest.mark.parametrize("build", BUILDERS)
def test_left_out_file_is_a_deletion_once_sparse_checkout_is_off(
    repo: Path, build: Callable[[Path], str]
) -> None:
    """The mark alone is not a sparse checkout: an agent can set it on any file."""
    _git(repo, "update-index", "--skip-worktree", "out/b.txt")
    _delete(repo)

    assert _changes(repo, build(repo)) == ["D\tout/b.txt"]


def test_left_out_file_is_a_deletion_without_a_patterns_file(repo: Path) -> None:
    """Git calls such a checkout not sparse, whatever the config and the marks say."""
    _check_out_sparsely(repo)
    (repo / ".git" / "info" / "sparse-checkout").unlink()

    assert "D\tout/b.txt" in _changes(repo, _fresh(repo))


def test_capture_from_a_directory_inside_a_sparse_checkout(repo: Path) -> None:
    _check_out_sparsely(repo)

    assert _fresh(repo / "src") == _git(repo, "rev-parse", "HEAD^{tree}")


@pytest.mark.parametrize("build", BUILDERS)
def test_what_is_on_disk_replaces_a_left_out_directory(
    repo: Path, build: Callable[[Path], str]
) -> None:
    _check_out_sparsely(repo)
    (repo / "out").symlink_to("src")

    assert _changes(repo, build(repo)) == ["A\tout", "D\tout/b.txt", "D\tout/c.txt"]


@pytest.mark.parametrize("build", BUILDERS)
def test_change_that_git_made_only_in_the_index_is_captured(
    repo: Path, build: Callable[[Path], str]
) -> None:
    """Git applies a pick to a left-out file without putting that file on disk."""
    _git(repo, "checkout", "-qb", "other")
    _edit(repo)
    _git(repo, "commit", "-qam", "edit")
    _git(repo, "checkout", "-q", "-")
    _check_out_sparsely(repo)
    _git(repo, "cherry-pick", "--no-commit", "other")
    assert not (repo / "out").exists()

    assert build(repo) == _git(repo, "rev-parse", "other^{tree}")


@pytest.mark.parametrize("set_up", [_turn_on_config_only, _check_out_sparsely])
@pytest.mark.parametrize("change", [_edit, _add])
def test_accepted_snapshot_can_be_committed(
    repo: Path, set_up: Callable[[Path], None], change: Callable[[Path], None]
) -> None:
    """Finalization refuses a commit whose tree is not the accepted one."""
    set_up(repo)
    change(repo)
    accepted = _fresh(repo)
    assert worktree_tree(repo) == accepted

    result = commit_uncommitted_changes_or_raise(repo, "finalize", expected_tree_sha=accepted)

    assert result.created_commit
    assert _git(repo, "rev-parse", "HEAD^{tree}") == accepted
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("build", BUILDERS)
@pytest.mark.parametrize("set_up", [_turn_on_config_only, _check_out_sparsely])
def test_linked_worktree_uses_its_own_sparse_checkout(
    repo: Path, build: Callable[[Path], str], set_up: Callable[[Path], None]
) -> None:
    """Every run works in a linked worktree."""
    linked = repo.parent / "linked"
    _git(repo, "worktree", "add", "-q", "--detach", str(linked))
    set_up(linked)

    assert build(linked) == _git(repo, "rev-parse", "HEAD^{tree}")
    _edit(linked)
    assert _changes(repo, build(linked)) == ["M\tout/b.txt"]


@pytest.mark.parametrize("inherited", [{}, {"user.name": "Someone"}])
def test_turning_sparse_checkout_off_keeps_config_from_the_environment(
    repo: Path, inherited: dict[str, str]
) -> None:
    _turn_on_config_only(repo)
    env = {**GIT_ENV, "GIT_CONFIG_COUNT": str(len(inherited))} if inherited else dict(GIT_ENV)
    for number, (name, value) in enumerate(inherited.items()):
        env |= {f"GIT_CONFIG_KEY_{number}": name, f"GIT_CONFIG_VALUE_{number}": value}

    def read(name: str) -> str:
        return subprocess.run(
            [GIT_BIN, "-C", str(repo), "config", name],
            env=without_sparse_checkout(env),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    assert read("core.sparseCheckout") == "false"
    assert read("index.sparse") == "false"
    assert read("user.name") == inherited.get("user.name", "Test")
