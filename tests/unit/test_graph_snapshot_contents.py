"""A snapshot's content is checked, whatever ``git status`` says about it.

An agent can commit a change, or have Git leave it out of status. The snapshot takes
it all the same, so it must pass the checks that an ordinary edit passes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from orchestrator.git import WorktreeError
from orchestrator.graph import FileStatePolicy
from orchestrator.graph_runtime import (
    capture_file_state_boundary,
    capture_worktree_file_state_baseline,
)
from orchestrator.graph_runtime.dispatch import RunnerBoundaryCapture, _capture_runner_boundary
from orchestrator.graph_runtime.errors import CompromisedFileStateError
from orchestrator.graph_runtime.file_state import AcceptedTrees, file_state_output_record
from tests.git_repositories import git, start_repo

Change = Callable[[Path], None]

# Random-looking, but the same in every run.
SECRET = b"KEY=" + base64.b64encode(hashlib.sha512(b"not a real key").digest()) + b"\n"
OTHER_SECRET = b"KEY=" + base64.b64encode(hashlib.sha512(b"nor is this").digest()) + b"\n"


def _git(repo: Path, *args: str) -> str:
    return git(list(args), cwd=repo)


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    start_repo(path)
    (path / ".env").write_text("MODE=test\n")
    (path / "notes.txt").write_text("old\n")
    (path / "other.txt").write_text("other\n")
    (path / "link").symlink_to("notes.txt")
    _commit(path)
    return path


def _capture(repo: Path, accepted: AcceptedTrees = AcceptedTrees()) -> RunnerBoundaryCapture:
    return _capture_runner_boundary(
        repo, FileStatePolicy(), "submission", snapshot_id="a" * 32, accepted=accepted
    )


def _baseline(repo: Path, *earlier: str) -> AcceptedTrees:
    tree = _capture(repo, AcceptedTrees(earlier=earlier)).snapshot.tree_sha
    return AcceptedTrees(baseline=tree, earlier=earlier)


def _refused_paths(repo: Path, accepted: AcceptedTrees) -> list[tuple[str, str | None]]:
    with pytest.raises(CompromisedFileStateError, match="rejected") as refusal:
        _capture(repo, accepted)
    assert refusal.value.classification is not None
    return [(item.path, item.reason) for item in refusal.value.classification.rejected_paths]


def _in_status(repo: Path, change: Change) -> None:
    change(repo)


def _committed(repo: Path, change: Change) -> None:
    change(repo)
    _commit(repo)


def _skip_worktree(repo: Path, change: Change) -> None:
    _git(repo, "update-index", "--skip-worktree", ".env", "link", "notes.txt", "other.txt")
    change(repo)


def _assume_unchanged(repo: Path, change: Change) -> None:
    _git(repo, "update-index", "--assume-unchanged", ".env", "link", "notes.txt", "other.txt")
    change(repo)


def _replaced_head_tree(repo: Path, change: Change) -> None:
    """Git then shows the changed tree wherever HEAD's own tree is asked for."""
    change(repo)
    _git(repo, "add", "-A")
    _git(repo, "replace", _git(repo, "rev-parse", "HEAD^{tree}"), _git(repo, "write-tree"))


HIDDEN_FROM_STATUS = [
    pytest.param(_skip_worktree, id="skip-worktree"),
    pytest.param(_assume_unchanged, id="assume-unchanged"),
    pytest.param(_replaced_head_tree, id="replaced-head-tree"),
]
WAYS = [
    pytest.param(_in_status, id="in-status"),
    pytest.param(_committed, id="committed"),
    *HIDDEN_FROM_STATUS,
]


def _secret(repo: Path) -> None:
    (repo / ".env").write_bytes(SECRET)


def _link(target: str) -> Change:
    def change(repo: Path) -> None:
        (repo / "link").unlink()
        (repo / "link").symlink_to(target)

    return change


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize(
    ("change", "refused"),
    [
        pytest.param(_secret, (".env", "secret"), id="secret"),
        pytest.param(_link("/etc/hosts"), ("link", "repo_escape"), id="absolute-link"),
        pytest.param(_link("../elsewhere"), ("link", "repo_escape"), id="relative-link"),
    ],
)
def test_rejected_content_is_refused_and_named_however_it_got_there(
    repo: Path, way: Callable[[Path, Change], None], change: Change, refused: tuple[str, str]
) -> None:
    accepted = _baseline(repo)
    way(repo, change)

    assert _refused_paths(repo, accepted) == [refused]


def test_new_secret_file_is_refused_after_a_commit(repo: Path) -> None:
    accepted = _baseline(repo)
    (repo / "config").mkdir()
    (repo / "config" / ".env.local").write_bytes(SECRET)
    _commit(repo)

    assert _refused_paths(repo, accepted) == [("config/.env.local", "secret")]


def _write_text(path: str, content: str) -> Change:
    def change(repo: Path) -> None:
        (repo / path).write_text(content)

    return change


def _prepare_conflict(repo: Path, theirs: Change, ours: Change) -> None:
    _git(repo, "checkout", "-qb", "theirs")
    _committed(repo, theirs)
    _git(repo, "checkout", "-q", "-")
    _committed(repo, ours)


def _merge_and_stop(repo: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        _git(repo, "merge", "theirs")
    assert "\nu " in "\n" + _git(repo, "status", "--porcelain=v2")


@pytest.mark.parametrize(
    ("theirs", "ours", "change", "refused"),
    [
        pytest.param(
            _write_text(".env", "MODE=a\n"),
            _write_text(".env", "MODE=b\n"),
            _secret,
            (".env", "secret"),
            id="secret",
        ),
        pytest.param(
            _link("other.txt"),
            _link(".env"),
            _link("/etc/hosts"),
            ("link", "repo_escape"),
            id="link",
        ),
    ],
)
def test_rejected_content_is_refused_in_an_unmerged_file(
    repo: Path, theirs: Change, ours: Change, change: Change, refused: tuple[str, str]
) -> None:
    _prepare_conflict(repo, theirs, ours)
    accepted = _baseline(repo)
    _merge_and_stop(repo)
    change(repo)

    assert _refused_paths(repo, accepted) == [refused]


def test_unmerged_file_is_listed_by_its_path(repo: Path) -> None:
    _prepare_conflict(repo, _write_text("notes.txt", "a\n"), _write_text("notes.txt", "b\n"))
    accepted = _baseline(repo)
    _merge_and_stop(repo)
    (repo / "notes.txt").write_text("resolved\n")

    capture = _capture(repo, accepted)

    assert [entry["path"] for entry in capture.entries] == ["notes.txt"]


@pytest.mark.parametrize("way", HIDDEN_FROM_STATUS)
def test_change_hidden_from_status_is_in_entries_record_and_tree(
    repo: Path, way: Callable[[Path, Change], None]
) -> None:
    accepted = _baseline(repo)
    status_before = capture_worktree_file_state_baseline(repo)

    def change(repo: Path) -> None:
        (repo / "notes.txt").write_text("new\n")
        (repo / "other.txt").unlink()

    way(repo, change)
    assert _git(repo, "status", "--porcelain") == ""

    boundary = capture_file_state_boundary(
        worktree_path=repo,
        run_id="run",
        node_id="worker",
        execution_id="execution",
        base_snapshot_id="base",
        baseline=status_before,
    )
    capture = _capture(repo, accepted)
    record = file_state_output_record(
        boundary,
        capture.snapshot,
        node_id="worker",
        execution_id="execution",
        base_snapshot_id="base",
        worktree_path=repo,
        inspection_boundary_entries=capture.entries,
        hidden=capture.hidden,
    )

    assert [(entry["path"], entry["file_type"]) for entry in capture.entries] == [
        ("notes.txt", "file"),
        ("other.txt", "missing"),
    ]
    assert "notes.txt" in json.dumps(record) and "other.txt" in json.dumps(record)
    tree = capture.snapshot.tree_sha
    assert _git(repo, "show", f"{tree}:notes.txt") == "new"
    assert _git(repo, "ls-tree", "--name-only", tree, "other.txt") == ""


def test_secret_looking_content_in_the_baseline_is_accepted(repo: Path) -> None:
    _secret(repo)
    _link("/etc/hosts")(repo)
    _commit(repo)
    accepted = _baseline(repo)
    (repo / "notes.txt").write_text("new\n")
    _commit(repo)

    capture = _capture(repo, accepted)

    assert _git(repo, "show", f"{capture.snapshot.tree_sha}:notes.txt") == "new"
    # The exemption is for that content, not for its path.
    (repo / ".env").write_bytes(OTHER_SECRET)
    assert _refused_paths(repo, accepted) == [(".env", "secret")]
    _commit(repo)
    assert _refused_paths(repo, accepted) == [(".env", "secret")]


def test_accepted_secret_moved_to_another_path_is_new_content(repo: Path) -> None:
    _secret(repo)
    _commit(repo)
    accepted = _baseline(repo)
    _git(repo, "mv", ".env", ".env.local")
    _commit(repo)

    assert _refused_paths(repo, accepted) == [(".env.local", "secret")]


def test_run_continues_after_a_refused_commit_changed_an_accepted_secret(repo: Path) -> None:
    """Recovery puts the files back, but HEAD keeps the commit that was refused."""
    _secret(repo)
    _commit(repo)
    first = _baseline(repo)
    (repo / ".env").write_bytes(OTHER_SECRET)
    _commit(repo)
    assert _refused_paths(repo, first) == [(".env", "secret")]
    _secret(repo)
    assert first.baseline is not None

    second = _baseline(repo, first.baseline)
    capture = _capture(repo, second)

    assert capture.snapshot.tree_sha == first.baseline
    # Taking the refused file from HEAD again leaves status clean.
    _git(repo, "checkout", "HEAD", "--", ".env")
    assert _git(repo, "status", "--porcelain") == ""
    assert _refused_paths(repo, second) == [(".env", "secret")]


def test_accepted_secret_may_come_back_after_another_execution_deleted_it(repo: Path) -> None:
    _secret(repo)
    _commit(repo)
    first = _baseline(repo)
    (repo / ".env").unlink()
    _commit(repo)
    assert first.baseline is not None
    second = _baseline(repo, first.baseline)
    _secret(repo)

    in_status = _capture(repo, second)
    _commit(repo)
    committed = _capture(repo, second)

    assert in_status.snapshot.tree_sha == committed.snapshot.tree_sha == first.baseline
    assert _refused_paths(repo, AcceptedTrees(baseline=second.baseline)) == [(".env", "secret")]


def test_missing_trees_do_not_widen_what_is_accepted(repo: Path) -> None:
    missing = "1" * 40
    accepted = _baseline(repo)
    _secret(repo)
    _commit(repo)

    with_cleaned_up_tree = AcceptedTrees(baseline=accepted.baseline, earlier=(missing,))
    assert _refused_paths(repo, with_cleaned_up_tree) == [(".env", "secret")]
    with pytest.raises(WorktreeError, match="missing"):
        _capture(repo, AcceptedTrees(baseline=missing))
