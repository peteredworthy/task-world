"""Which source changes make captured rejection evidence unfit for replay."""

import asyncio
from pathlib import Path

import pytest

from orchestrator.graph_runtime import capture_source_identity
from orchestrator.graph_runtime.rejection_evidence import SourceIdentity
from tests.git_repositories import commit_file, git, init_repo


@pytest.fixture
def source(tmp_path: Path) -> Path:
    init_repo(tmp_path)
    (tmp_path / "src" / "orchestrator").mkdir(parents=True)
    commit_file(tmp_path, "src/orchestrator/a.py", "a = 1\n", "Add source")
    return tmp_path


def _identity(root: Path) -> SourceIdentity:
    return asyncio.run(capture_source_identity(root))


def test_source_identity_follows_every_kind_of_source_change(source: Path) -> None:
    clean = _identity(source)
    assert clean.complete
    assert clean.head_commit == git(["rev-parse", "HEAD"], cwd=source)
    (source / "notes.txt").write_text("not source")
    assert _identity(source) == clean

    tracked = source / "src/orchestrator/a.py"
    tracked.write_text("a = 2\n")
    edited = _identity(source)
    assert edited.complete
    tracked.write_text("a = 3\n")
    edited_again = _identity(source)
    tracked.write_text("a = 1\n")
    assert _identity(source) == clean

    # Git reports only the names of untracked files; their contents count too.
    new = source / "src/orchestrator/new.py"
    new.write_text("b = 1\n")
    added = _identity(source)
    assert added.complete
    new.write_text("b = 2\n")
    added_again = _identity(source)
    new.rename(new.with_name("renamed.py"))
    renamed = _identity(source)
    distinct = [clean, edited, edited_again, added, added_again, renamed]
    assert len({identity.model_dump_json() for identity in distinct}) == len(distinct)


def test_source_identity_reads_new_files_below_the_repository_root(source: Path) -> None:
    nested = source / "vendored"
    new = nested / "src/orchestrator/new.py"
    new.parent.mkdir(parents=True)
    new.write_text("b = 1\n")
    added = _identity(nested)
    new.write_text("b = 2\n")
    assert added.complete and _identity(nested) != added


def test_source_identity_admits_when_it_is_incomplete(source: Path, tmp_path: Path) -> None:
    with (source / "src/orchestrator/huge.bin").open("wb") as huge:
        huge.truncate(64 * 1024 * 1024)
    assert not _identity(source).complete
    assert not _identity(tmp_path / "missing").complete
