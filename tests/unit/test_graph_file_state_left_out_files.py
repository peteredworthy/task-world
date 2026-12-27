"""Content that only the index holds passes the same checks as a file on disk.

A sparse checkout takes a staged file off the disk and keeps it in the index. The
snapshot takes it from there, so the checks must look there too.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest

from orchestrator.git import commit_uncommitted_changes_or_raise
from orchestrator.graph import FileStatePolicy
from orchestrator.graph_runtime import (
    capture_file_state_boundary,
    capture_worktree_file_state_baseline,
    collect_worktree_status,
)
from orchestrator.graph_runtime.dispatch import _capture_runner_boundary
from orchestrator.graph_runtime.errors import CompromisedFileStateError
from tests.git_repositories import git, start_repo

# Random-looking, but the same in every run.
SECRET = b"KEY=" + base64.b64encode(hashlib.sha512(b"not a real key").digest()) + b"\n"
SPARSE_CHECKOUTS = [
    pytest.param(["--no-cone", "/src/"], id="no-cone"),
    pytest.param(["--cone", "src"], id="cone"),
    pytest.param(["--cone", "--sparse-index", "src"], id="sparse-index"),
]


def _git(repo: Path, *args: str) -> str:
    return git(list(args), cwd=repo)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    (path / "src").mkdir(parents=True)
    (path / "out").mkdir()
    start_repo(path)
    (path / "src" / "x.txt").write_text("x\n")
    (path / "out" / "b.txt").write_text("old\n")
    (path / "out" / ".env").write_text("MODE=test\n")
    (path / "out" / "link").symlink_to("b.txt")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "files")
    return path


def _stage_and_leave_out(repo: Path, sparse_checkout: list[str] | None = None) -> None:
    _git(repo, "add", "-A")
    _git(repo, "sparse-checkout", "set", *(sparse_checkout or ["--no-cone", "/src/"]))
    assert not (repo / "out").exists()


def _capture(repo: Path, label: str = "submission"):
    return _capture_runner_boundary(repo, FileStatePolicy(), label, snapshot_id="a" * 32)


def _new_secret(repo: Path) -> None:
    (repo / "out" / ".env.local").write_bytes(SECRET)


def _secret_in_a_committed_file(repo: Path) -> None:
    (repo / "out" / ".env").write_bytes(SECRET)


def _renamed_secret(repo: Path) -> None:
    """Git reports a rename in a record of another shape."""
    (repo / "out" / "notes.txt").write_bytes(SECRET)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "notes")
    _git(repo, "mv", "out/notes.txt", "out/.env.local")


def _link(target: str) -> Callable[[Path], None]:
    def change(repo: Path) -> None:
        (repo / "out" / "link").unlink()
        (repo / "out" / "link").symlink_to(target)

    return change


REFUSED = [
    pytest.param(_new_secret, id="new-secret"),
    pytest.param(_secret_in_a_committed_file, id="changed-secret"),
    pytest.param(_renamed_secret, id="renamed-secret"),
    pytest.param(_link("/etc/hosts"), id="absolute-link"),
    pytest.param(_link("../../elsewhere"), id="relative-link"),
]


@pytest.mark.parametrize("change", REFUSED)
def test_rejected_content_is_refused_on_disk(repo: Path, change: Callable[[Path], None]) -> None:
    change(repo)

    with pytest.raises(CompromisedFileStateError, match="rejected"):
        _capture(repo)


@pytest.mark.parametrize("sparse_checkout", SPARSE_CHECKOUTS)
@pytest.mark.parametrize("change", REFUSED)
def test_rejected_content_is_refused_when_only_the_index_holds_it(
    repo: Path, change: Callable[[Path], None], sparse_checkout: list[str]
) -> None:
    change(repo)
    _stage_and_leave_out(repo, sparse_checkout)

    with pytest.raises(CompromisedFileStateError, match="rejected"):
        _capture(repo)


def test_submission_names_the_left_out_secret_it_rejects(repo: Path) -> None:
    baseline = capture_worktree_file_state_baseline(repo)
    _new_secret(repo)
    _stage_and_leave_out(repo)

    boundary = capture_file_state_boundary(
        worktree_path=repo,
        run_id="run",
        node_id="worker",
        execution_id="execution",
        base_snapshot_id="base",
        baseline=baseline,
    )

    assert [(item.path, item.reason) for item in boundary.classification.rejected_paths] == [
        ("out/.env.local", "secret")
    ]


def test_replacement_object_cannot_disguise_a_left_out_secret(repo: Path) -> None:
    _new_secret(repo)
    _stage_and_leave_out(repo)
    harmless = _git(repo, "rev-parse", "HEAD:out/.env")
    _git(repo, "replace", _git(repo, "rev-parse", ":out/.env.local"), harmless)

    with pytest.raises(CompromisedFileStateError, match="rejected"):
        _capture(repo)


@pytest.mark.parametrize("sparse_checkout", SPARSE_CHECKOUTS)
def test_allowed_left_out_change_is_in_status_entries_tree_and_commit(
    repo: Path, sparse_checkout: list[str]
) -> None:
    (repo / "out" / "b.txt").write_text("new\n")
    (repo / "out" / ".env").write_text("MODE=prod\n")
    _link(".env")(repo)
    on_disk = {
        (item.path, item.status, item.size_bytes, item.entropy)
        for item in collect_worktree_status(repo).tracked_modified
    }
    _stage_and_leave_out(repo, sparse_checkout)

    status = collect_worktree_status(repo)
    capture = _capture(repo)

    changed = ["out/.env", "out/b.txt", "out/link"]
    # The same facts as on disk, apart from the state that `git add` moved on.
    assert {
        (item.path, "." + (item.status or "")[0], item.size_bytes, item.entropy)
        for item in status.tracked_modified
    } == on_disk
    assert [(entry["path"], entry["file_type"]) for entry in capture.entries] == [
        ("out/.env", "file"),
        ("out/b.txt", "file"),
        ("out/link", "symlink"),
    ]
    tree = capture.snapshot.tree_sha
    assert _git(repo, "diff-tree", "-r", "--name-only", "HEAD", tree).splitlines() == changed
    assert _git(repo, "show", f"{tree}:out/b.txt") == "new"
    commit_uncommitted_changes_or_raise(repo, "finalize", expected_tree_sha=tree)
    assert _git(repo, "rev-parse", "HEAD^{tree}") == tree


def _put_back_unannounced(repo: Path, content: bytes) -> None:
    """Write a left-out file, with the setting that has Git report it as absent."""
    _stage_and_leave_out(repo)
    _git(repo, "config", "sparse.expectFilesOutsideOfPatterns", "true")
    (repo / "out").mkdir()
    (repo / "out" / ".env").write_bytes(content)
    assert _git(repo, "status", "--porcelain") == ""


def test_config_cannot_hide_a_secret_written_over_a_left_out_file(repo: Path) -> None:
    _put_back_unannounced(repo, SECRET)

    with pytest.raises(CompromisedFileStateError, match="rejected"):
        _capture(repo)


def test_file_written_over_a_left_out_file_is_listed_captured_and_committed(repo: Path) -> None:
    _put_back_unannounced(repo, b"MODE=prod\n")

    capture = _capture(repo)

    tree = capture.snapshot.tree_sha
    assert [entry["path"] for entry in capture.entries] == ["out/.env"]
    assert _git(repo, "show", f"{tree}:out/.env") == "MODE=prod"
    commit_uncommitted_changes_or_raise(repo, "finalize", expected_tree_sha=tree)
    assert _git(repo, "rev-parse", "HEAD^{tree}") == tree


def test_unchanged_left_out_files_are_present_and_not_listed(repo: Path) -> None:
    """Even a committed file that the checks would refuse as a new change."""
    _new_secret(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "already accepted")
    _stage_and_leave_out(repo)

    capture = _capture(repo)

    assert capture.entries == []
    assert capture.snapshot.tree_sha == _git(repo, "rev-parse", "HEAD^{tree}")


def _delta(repo: Path, change: Callable[[], None]) -> list[str]:
    baseline = capture_worktree_file_state_baseline(repo)
    change()
    boundary = capture_file_state_boundary(
        worktree_path=repo,
        run_id="run",
        node_id="worker",
        execution_id="execution",
        base_snapshot_id="base",
        baseline=baseline,
    )
    return [item.path for item in boundary.classification.paths]


def _stage_content(repo: Path, path: str, content: str, mode: str = "100644") -> None:
    """Change the index alone, as Git does for a pick that touches a left-out file."""
    source = repo.parent / "content"
    source.write_text(content)
    blob = _git(repo, "hash-object", "-w", "--no-filters", str(source))
    _git(repo, "update-index", "--cacheinfo", f"{mode},{blob},{path}")
    _git(repo, "update-index", "--skip-worktree", path)


def test_second_change_to_a_left_out_file_belongs_to_the_execution_that_made_it(
    repo: Path,
) -> None:
    """Git reports "M." both times, and there is no file to tell them apart."""
    (repo / "out" / "b.txt").write_text("first\n")
    _stage_and_leave_out(repo)

    assert _delta(repo, lambda: None) == []
    assert _delta(repo, lambda: _stage_content(repo, "out/b.txt", "second\n")) == ["out/b.txt"]
    assert _delta(repo, lambda: _stage_content(repo, "out/b.txt", "second\n")) == []
    assert _delta(repo, lambda: _stage_content(repo, "out/link", "second")) == ["out/link"]


def test_leaving_out_an_earlier_change_is_not_a_change(repo: Path) -> None:
    (repo / "out" / "b.txt").write_text("staged earlier\n")
    _link(".env")(repo)
    _git(repo, "add", "-A")

    assert _delta(repo, lambda: _stage_and_leave_out(repo)) == []


def test_staged_file_that_was_then_deleted_is_a_deletion(repo: Path) -> None:
    """Its content is in the index too, but not in the snapshot."""
    _new_secret(repo)
    _git(repo, "add", "-A")
    (repo / "out" / ".env.local").unlink()

    capture = _capture(repo)

    assert [(entry["path"], entry["file_type"]) for entry in capture.entries] == [
        ("out/.env.local", "missing")
    ]
    assert capture.snapshot.tree_sha == _git(repo, "rev-parse", "HEAD^{tree}")
