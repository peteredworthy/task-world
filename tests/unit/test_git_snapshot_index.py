"""A kept snapshot index must give the tree that a fresh one gives."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from orchestrator.git import SnapshotIndexCache, prepare_snapshot
from tests.git_repositories import GIT_BIN, init_repo

LONG_AGO = time.time() - 900


def _git(repo: Path, *args: str, index: Path | None = None, stdin: bytes = b"") -> bytes:
    env = {**os.environ, **({"GIT_INDEX_FILE": str(index)} if index else {})}
    return subprocess.run(
        [GIT_BIN, "-C", str(repo), *args], check=True, capture_output=True, env=env, input=stdin
    ).stdout


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    init_repo(repo)
    (repo / "sub" / "deep").mkdir(parents=True)
    (repo / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    (repo / "sub" / "b.txt").write_bytes(b"three\r\nfour\r\n")
    (repo / "sub" / "deep" / "c.dat").write_bytes(b"data\n")
    (repo / ".gitignore").write_text("sub/.gitattributes\n")
    _commit(repo, "files")
    _age(repo)
    return repo


def _age(repo: Path) -> None:
    """Give files an old modification time, so Git has no reason of its own to re-read them."""
    for name in _git(repo, "ls-files", "-z").decode().split("\0"):
        if name and (repo / name).exists():
            os.utime(repo / name, (LONG_AGO, LONG_AGO))


def _tree(repo: Path, cache: SnapshotIndexCache | None = None) -> str:
    return prepare_snapshot(repo, "capture", snapshot_id="a" * 32, index_cache=cache).tree_sha


def _hidden_edit(path: Path) -> None:
    """Change the content but keep the size and the modification time."""
    before = path.stat()
    content = path.read_bytes()
    path.write_bytes(bytes([content[0] ^ 1]) + content[1:])
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def _nothing(repo: Path) -> None:
    pass


def _edit(repo: Path) -> None:
    _hidden_edit(repo / "a.txt")


def _delete(repo: Path) -> None:
    (repo / "sub" / "b.txt").unlink()


def _make_executable(repo: Path) -> None:
    (repo / "a.txt").chmod(0o755)


def _swap_for_symlink(repo: Path) -> None:
    (repo / "a.txt").unlink()
    (repo / "a.txt").symlink_to("sub/b.txt")


def _swap_directory_for_file(repo: Path) -> None:
    (repo / "sub" / "deep" / "c.dat").unlink()
    (repo / "sub" / "deep").rmdir()
    (repo / "sub" / "deep").write_text("now a file")


def _add_untracked(repo: Path) -> None:
    (repo / "sub" / "new.txt").write_text("new")


def _commit_an_edit(repo: Path) -> None:
    _hidden_edit(repo / "a.txt")
    (repo / "sub" / "new.txt").write_text("new")
    _commit(repo, "moved HEAD")


def _hide_with_assume_unchanged(repo: Path) -> None:
    _git(repo, "update-index", "--assume-unchanged", "a.txt")
    _hidden_edit(repo / "a.txt")


def _hide_with_skip_worktree(repo: Path) -> None:
    _git(repo, "update-index", "--skip-worktree", "a.txt")
    _hidden_edit(repo / "a.txt")


@pytest.mark.parametrize(
    "change",
    [
        _nothing,
        _edit,
        _delete,
        _make_executable,
        _swap_for_symlink,
        _swap_directory_for_file,
        _add_untracked,
        _commit_an_edit,
        _hide_with_assume_unchanged,
        _hide_with_skip_worktree,
    ],
)
def test_reused_index_sees_every_change(tmp_path: Path, change: Callable[[Path], None]) -> None:
    repo = _make_repo(tmp_path)
    cache = SnapshotIndexCache(min_index_bytes=0)
    unchanged = _tree(repo, cache)
    change(repo)

    captured = _tree(repo, cache)

    assert cache.reuses == 1
    assert captured == _tree(repo)
    assert (captured == unchanged) == (change is _nothing)


def test_repository_config_cannot_hide_an_edit_from_a_reused_index(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _git(repo, "config", "core.trustctime", "false")
    _git(repo, "config", "core.checkStat", "minimal")
    _git(repo, "config", "core.ignoreStat", "true")
    cache = SnapshotIndexCache(min_index_bytes=0)
    unchanged = _tree(repo, cache)
    _hidden_edit(repo / "a.txt")

    captured = _tree(repo, cache)

    assert cache.reuses == 1
    assert captured == _tree(repo) != unchanged


def test_kept_index_does_not_depend_on_files_in_the_git_directory(tmp_path: Path) -> None:
    """With a split index, Git would keep most of it where an agent may write."""
    repo = _make_repo(tmp_path)
    _git(repo, "config", "core.splitIndex", "true")
    cache = SnapshotIndexCache(min_index_bytes=0)
    unchanged = _tree(repo, cache)
    for shared in (repo / ".git").glob("sharedindex.*"):
        shared.unlink()

    assert _tree(repo, cache) == unchanged
    assert cache.reuses == 1


def _root_attributes(repo: Path) -> None:
    (repo / ".gitattributes").write_text("*.txt text\n")


def _ignored_nested_attributes(repo: Path) -> None:
    (repo / "sub" / ".gitattributes").write_text("*.txt text\n")


def _repository_attributes(repo: Path) -> None:
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("*.txt text\n")


def _configured_attributes(repo: Path) -> None:
    rules = repo.parent / "rules"
    rules.write_text("*.txt text\n")
    _git(repo, "config", "core.attributesFile", str(rules))


@pytest.mark.parametrize(
    "change",
    [
        _root_attributes,
        _ignored_nested_attributes,
        _repository_attributes,
        _configured_attributes,
    ],
)
def test_new_content_rules_start_a_fresh_index(
    tmp_path: Path, change: Callable[[Path], None]
) -> None:
    """These change what Git stores for files that nobody edited."""
    repo = _make_repo(tmp_path)
    cache = SnapshotIndexCache(min_index_bytes=0)
    unchanged = _tree(repo, cache)
    change(repo)

    captured = _tree(repo, cache)

    assert captured == _tree(repo) != unchanged
    assert cache.reuses == 0
    assert _tree(repo, cache) == captured
    assert cache.reuses == 1


def test_edited_rules_file_outside_the_checkout_starts_a_fresh_index(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    _configured_attributes(repo)
    (tmp_path / "rules").write_text("# none yet\n")
    cache = SnapshotIndexCache(min_index_bytes=0)
    unchanged = _tree(repo, cache)
    (tmp_path / "rules").write_text("*.txt text\n")

    assert _tree(repo, cache) == _tree(repo) != unchanged
    assert cache.reuses == 0


def test_committed_rules_count_when_the_file_is_missing(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / ".gitattributes").write_text("# none yet\n")
    _commit(repo, "rules")
    _age(repo)
    (repo / ".gitattributes").unlink()
    cache = SnapshotIndexCache(min_index_bytes=0)
    _tree(repo, cache)
    # Commit different rules without ever putting the file back.
    index = tmp_path / "index"
    rules = tmp_path / "rules"
    rules.write_text("*.txt text\n")
    blob = _git(repo, "hash-object", "-w", str(rules)).decode().strip()
    _git(repo, "read-tree", "HEAD", index=index)
    _git(repo, "update-index", "--cacheinfo", f"100644,{blob},.gitattributes", index=index)
    _git(repo, "commit", "-m", "new rules", index=index)

    assert _tree(repo, cache) == _tree(repo)
    assert cache.reuses == 0


def test_config_that_depends_on_the_branch_starts_a_fresh_index(tmp_path: Path) -> None:
    """Switching branch turns this config on without changing any file."""
    repo = _make_repo(tmp_path)
    rules = tmp_path / "rules"
    rules.write_text("*.txt text\n")
    extra = tmp_path / "extra-config"
    extra.write_text(f"[core]\n\tattributesFile = {rules}\n")
    _git(repo, "config", "includeIf.onbranch:other.path", str(extra))
    cache = SnapshotIndexCache(min_index_bytes=0)
    unchanged = _tree(repo, cache)
    _git(repo, "checkout", "-b", "other")

    assert _tree(repo, cache) == _tree(repo) != unchanged
    assert cache.reuses == 0


@pytest.mark.parametrize("place", [".gitattributes", "sub/.gitattributes", ".git/info/attributes"])
def test_rules_that_come_and_go_while_git_reads_are_not_kept(tmp_path: Path, place: str) -> None:
    repo = _make_repo(tmp_path)
    cache = SnapshotIndexCache(min_index_bytes=0)
    index = tmp_path / "index"

    rules = repo / place
    rules.parent.mkdir(exist_ok=True)

    def git_with_a_brief_rule(args: list[str], stdin: bytes = b"") -> bytes:
        if "add" not in args:
            return _git(repo, *args, index=index, stdin=stdin)
        rules.write_text("*.txt text\n")
        try:
            return _git(repo, *args, index=index, stdin=stdin)
        finally:
            rules.unlink()

    cache.stage_tracked_files(repo, index, git_with_a_brief_rule)

    assert _tree(repo, cache) == _tree(repo)
    assert cache.reuses == 0


def test_filter_named_by_the_repository_is_run_every_time(tmp_path: Path) -> None:
    """Its program can change while the config and attributes stay the same."""
    repo = _make_repo(tmp_path)
    program = tmp_path / "clean.sh"
    program.write_text("#!/bin/sh\ncat\n")
    program.chmod(0o755)
    _git(repo, "config", "filter.custom.clean", str(program))
    (repo / ".gitattributes").write_text("*.dat filter=custom\n")
    _commit(repo, "filter")
    _age(repo)
    cache = SnapshotIndexCache(min_index_bytes=0)
    unchanged = _tree(repo, cache)
    program.write_text("#!/bin/sh\ntr a-z A-Z\n")

    assert _tree(repo, cache) == _tree(repo) != unchanged
    assert cache.reuses == 0


def test_linked_worktree_follows_the_rules_of_its_main_repository(tmp_path: Path) -> None:
    main = _make_repo(tmp_path)
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "--detach", str(linked))
    _age(linked)
    cache = SnapshotIndexCache(min_index_bytes=0)
    unchanged = _tree(linked, cache)
    assert _tree(linked, cache) == unchanged
    assert cache.reuses == 1
    _repository_attributes(main)

    assert _tree(linked, cache) == _tree(linked) != unchanged
    assert cache.reuses == 1


def test_tracked_path_that_is_not_text_does_not_stop_a_capture(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    blob = _git(repo, "rev-parse", "HEAD:a.txt").strip()
    entry = b"100644 " + blob + b"\tsub/not-\xff-text\0"
    _git(repo, "update-index", "-z", "--index-info", stdin=entry)
    _git(repo, "commit", "-m", "odd name")
    cache = SnapshotIndexCache(min_index_bytes=0)

    assert _tree(repo, cache) == _tree(repo, cache) == _tree(repo)
    assert cache.reuses == 1


def test_small_index_is_not_kept(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    cache = SnapshotIndexCache()

    assert _tree(repo, cache) == _tree(repo, cache) == _tree(repo)
    assert cache.reuses == 0


def test_repository_without_a_commit_can_be_captured(tmp_path: Path) -> None:
    repo = tmp_path / "unborn"
    repo.mkdir()
    _git(repo, "init")
    (repo / "first.txt").write_text("first")

    assert _tree(repo, SnapshotIndexCache(min_index_bytes=0)) == _tree(repo)


def test_only_the_most_recent_worktrees_are_kept(tmp_path: Path) -> None:
    first, second = tmp_path / "one", tmp_path / "two"
    for parent in (first, second):
        parent.mkdir()
    one, two = _make_repo(first), _make_repo(second)
    cache = SnapshotIndexCache(min_index_bytes=0, max_worktrees=1)
    _tree(one, cache)
    _tree(two, cache)
    _tree(two, cache)
    assert cache.reuses == 1

    _tree(one, cache)

    assert cache.reuses == 1
