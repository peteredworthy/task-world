"""A boundary lists the same changes whether or not the agent committed them.

Each case makes one change in two equal repositories and commits it in one of them.
What an execution records may not depend on that.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from orchestrator.git.worktree import WORKTREE_METADATA_PATHS
from orchestrator.graph import (
    INSPECTION_KEY,
    LEGACY_CACHE_AUTHORITY_V1,
    FileStateDeclaration,
    FileStatePolicy,
    RunnerBoundaryEntry,
    derive_recovery_paths,
)
from orchestrator.graph_runtime import (
    capture_file_state_boundary,
    capture_worktree_file_state_baseline,
)
from orchestrator.graph_runtime.dispatch import RunnerBoundaryCapture, _capture_runner_boundary
from orchestrator.graph_runtime.file_state import (
    AcceptedTrees,
    WorktreeFileStateBaseline,
    file_state_output_record,
)
from tests.git_repositories import git, start_repo

Change = Callable[[Path], None]
POLICY = FileStatePolicy()


def _write(path: str, content: str) -> Change:
    def change(repo: Path) -> None:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(content)

    return change


def _delete(path: str) -> Change:
    return lambda repo: (repo / path).unlink()


def _rename(old: str, new: str) -> Change:
    return lambda repo: None if (repo / old).rename(repo / new) else None


def _link(path: str, target: str) -> Change:
    return lambda repo: (repo / path).symlink_to(target)


def _together(*changes: Change) -> Change:
    def change(repo: Path) -> None:
        for one in changes:
            one(repo)

    return change


def _nothing(repo: Path) -> None:
    pass


def _commit(repo: Path) -> None:
    git(["add", "-A"], cwd=repo)
    git(["commit", "-qm", "work", "--allow-empty"], cwd=repo)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository that also has what an earlier, accepted execution left in it."""
    path = tmp_path / "repo"
    path.mkdir()
    start_repo(path)
    for name in ("clean.txt", "gone.txt", "earlier-edit.txt", "earlier-delete.txt"):
        _write(name, "start\n")(path)
    _write("folder/file.txt", "start\n")(path)
    _write(".gitignore", "\n".join(["*.log", *WORKTREE_METADATA_PATHS]) + "\n")(path)
    _commit(path)
    _write("earlier-edit.txt", "earlier\n")(path)
    _write("earlier-new.txt", "earlier\n")(path)
    _write("earlier.log", "earlier\n")(path)
    _delete("earlier-delete.txt")(path)
    for name in WORKTREE_METADATA_PATHS:
        _write(name, "{}\n")(path)
    return path


class _Execution:
    def __init__(self, repo: Path, policy: FileStatePolicy = POLICY) -> None:
        self.repo = repo
        self.policy = policy
        self.status: WorktreeFileStateBaseline = capture_worktree_file_state_baseline(repo, policy)
        self.baseline = self._capture("baseline")
        self.accepted = AcceptedTrees(
            baseline=self.baseline.snapshot.tree_sha, listed=self.entries(self.baseline)
        )

    def _capture(
        self, label: str, accepted: AcceptedTrees = AcceptedTrees(), force: tuple[str, ...] = ()
    ) -> RunnerBoundaryCapture:
        return _capture_runner_boundary(
            self.repo,
            self.policy,
            LEGACY_CACHE_AUTHORITY_V1,
            label,
            snapshot_id="a" * 32,
            force_include_paths=list(force),
            accepted=accepted,
        )

    def submit(self) -> tuple[RunnerBoundaryCapture, dict[str, Any]]:
        identity = {"node_id": "worker", "execution_id": "run-1", "base_snapshot_id": "base"}
        boundary = capture_file_state_boundary(
            worktree_path=self.repo,
            run_id="run",
            policy=self.policy,
            baseline=self.status,
            **identity,
        )
        capture = self._capture("submission", self.accepted, boundary.force_include_paths)
        record: dict[str, Any] = file_state_output_record(
            boundary,
            capture.snapshot,
            worktree_path=self.repo,
            inspection_boundary_entries=capture.entries,
            hidden=capture.hidden,
            **identity,
        )
        return capture, record

    @staticmethod
    def entries(capture: RunnerBoundaryCapture) -> tuple[RunnerBoundaryEntry, ...]:
        return tuple(RunnerBoundaryEntry.model_validate(entry) for entry in capture.entries)


def _inspected(record: dict[str, Any]) -> dict[str, str | None]:
    inspection = record["git"]["diff_summary"][INSPECTION_KEY]
    return {entry["path"]: entry["utf8_text"] for entry in inspection["entries"]}


CHANGES = [
    pytest.param(_nothing, set(), id="nothing"),
    pytest.param(_write("clean.txt", "new\n"), {"clean.txt"}, id="edit"),
    pytest.param(_write("made/new.txt", "new\n"), {"made/new.txt"}, id="add"),
    pytest.param(_delete("gone.txt"), {"gone.txt"}, id="delete"),
    pytest.param(_rename("gone.txt", "came.txt"), {"gone.txt", "came.txt"}, id="rename"),
    pytest.param(_link("link", "clean.txt"), {"link"}, id="link"),
    pytest.param(lambda repo: (repo / "clean.txt").chmod(0o755), {"clean.txt"}, id="mode"),
    pytest.param(
        _together(
            _delete("folder/file.txt"),
            lambda repo: (repo / "folder").rmdir(),
            _write("folder", "new\n"),
        ),
        {"folder", "folder/file.txt"},
        id="folder-to-file",
    ),
    pytest.param(
        _together(_delete("clean.txt"), _write("clean.txt/inside", "new\n")),
        {"clean.txt", "clean.txt/inside"},
        id="file-to-folder",
    ),
    pytest.param(_write("earlier-edit.txt", "new\n"), {"earlier-edit.txt"}, id="edit-of-edit"),
    pytest.param(_write("earlier-new.txt", "new\n"), {"earlier-new.txt"}, id="edit-of-new"),
    pytest.param(_write("earlier-delete.txt", "new\n"), {"earlier-delete.txt"}, id="recreate"),
    pytest.param(_write("earlier-edit.txt", "start\n"), {"earlier-edit.txt"}, id="undo-edit"),
    pytest.param(_delete("earlier-new.txt"), {"earlier-new.txt"}, id="undo-new"),
    pytest.param(_write("earlier.log", "new\n"), {"earlier.log"}, id="edit-of-ignored"),
    pytest.param(_delete("earlier.log"), {"earlier.log"}, id="delete-ignored"),
    pytest.param(
        _together(*(_delete(path) for path in WORKTREE_METADATA_PATHS)), set(), id="metadata"
    ),
]


@pytest.mark.parametrize(("change", "changed"), CHANGES)
def test_commit_does_not_change_what_is_recorded(
    repo: Path, tmp_path: Path, change: Change, changed: set[str]
) -> None:
    committed = tmp_path / "committed"
    shutil.copytree(repo, committed, symlinks=True)
    left, taken = _Execution(repo), _Execution(committed)
    for path in (repo, committed):
        change(path)
    _commit(committed)

    left_capture, left_record = left.submit()
    capture, record = taken.submit()

    assert capture.entries == left_capture.entries
    assert capture.boundary_hash == left_capture.boundary_hash
    assert record["paths"] == left_record["paths"]
    assert _inspected(record) == _inspected(left_record)
    assert {entry["path"] for entry in record["paths"]} == changed
    entries = taken.entries(capture)
    assert changed <= set(derive_recovery_paths(taken.accepted.listed, entries, entries, []))


def test_staged_files_of_an_earlier_execution_are_not_changes_of_this_one(repo: Path) -> None:
    execution = _Execution(repo)
    _write("clean.txt", "new\n")(repo)
    git(["add", "-A"], cwd=repo)

    _, record = execution.submit()

    assert [entry["path"] for entry in record["paths"]] == ["clean.txt"]


def test_file_changed_in_a_commit_and_changed_back_is_not_a_change(repo: Path) -> None:
    execution = _Execution(repo)
    _write("clean.txt", "new\n")(repo)
    _commit(repo)
    _write("clean.txt", "start\n")(repo)

    _, record = execution.submit()

    assert record["paths"] == []


def test_same_edit_as_a_refused_commit_is_a_change(repo: Path) -> None:
    """Recovery keeps the commit, so repeating its edit leaves the status clean."""
    first = _Execution(repo)
    _write("clean.txt", "new\n")(repo)
    _commit(repo)
    _write("clean.txt", "start\n")(repo)
    second = _Execution(repo)
    assert second.accepted.baseline == first.accepted.baseline
    _write("clean.txt", "new\n")(repo)
    assert "clean.txt" not in git(["status", "--porcelain"], cwd=repo)

    capture, record = second.submit()

    assert "clean.txt" in {entry["path"] for entry in capture.entries}
    assert [(entry["path"], entry["status"]) for entry in record["paths"]] == [("clean.txt", ".M")]


def test_committed_cache_is_listed_because_the_snapshot_then_holds_it(repo: Path) -> None:
    execution = _Execution(repo)
    _write("pkg/__pycache__/module.pyc", "cache\n")(repo)
    _, uncommitted = execution.submit()
    assert uncommitted["paths"] == []
    _commit(repo)

    capture, record = execution.submit()

    path = "pkg/__pycache__/module.pyc"
    assert git(["ls-tree", "-r", "--name-only", capture.snapshot.tree_sha, path], cwd=repo) == path
    assert [(entry["path"], entry["classification"]) for entry in record["paths"]] == [
        (path, "tracked_change")
    ]


def test_committed_nested_repository_is_listed_without_content(repo: Path) -> None:
    execution = _Execution(repo)
    nested = repo / "nested"
    _write("nested/file.txt", "inside\n")(repo)
    start_repo(nested)
    _commit(nested)
    _commit(repo)

    capture, record = execution.submit()

    assert [entry["path"] for entry in record["paths"]] == ["nested"]
    assert {e["path"]: e["file_type"] for e in capture.entries}["nested"] == "missing"
    assert _inspected(record)["nested"] is None


def test_committed_files_keep_the_class_that_the_run_declares(repo: Path) -> None:
    policy = FileStatePolicy(
        declarations=(
            FileStateDeclaration("dist/**", "build_output"),
            FileStateDeclaration(
                "data/**", "external_artifact", origin="download", retention="run"
            ),
        )
    )
    execution = _Execution(repo, policy)
    _write("dist/app.js", "built\n")(repo)
    _write("data/set.csv", "1,2\n")(repo)
    _, uncommitted = execution.submit()
    _commit(repo)

    _, record = execution.submit()

    assert record["paths"] == uncommitted["paths"]
    assert [entry["classification"] for entry in record["paths"]] == [
        "external_artifact",
        "build_output",
    ]
