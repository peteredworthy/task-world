"""One Git process reads objects and compares trees, with the result Git itself gives."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.git import WorktreeError, open_git_objects
from tests.git_repositories import git, start_repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    start_repo(path)
    return path


def _tree(repo: Path) -> str:
    git(["add", "-A"], cwd=repo)
    return git(["write-tree"], cwd=repo)


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(content)


def test_changes_are_those_of_git_diff_tree(repo: Path) -> None:
    _write(
        repo,
        {
            "same/a.txt": "a\n",
            "deep/er/changed.txt": "old\n",
            "deep/er/mode.sh": "run\n",
            "gone/b.txt": "b\n",
            "file-to-folder": "x\n",
            "folder-to-file/c.txt": "c\n",
            "file-to-link": "notes\n",
            "a b\u00e9.txt": "spaced\n",
        },
    )
    old = _tree(repo)
    _write(repo, {"deep/er/changed.txt": "new\n", "a b\u00e9.txt": "other\n", "new/d.txt": "d\n"})
    (repo / "deep" / "er" / "mode.sh").chmod(0o755)
    (repo / "gone" / "b.txt").unlink()
    (repo / "file-to-folder").unlink()
    _write(repo, {"file-to-folder/x.txt": "x\n"})
    (repo / "folder-to-file" / "c.txt").unlink()
    (repo / "folder-to-file").rmdir()
    _write(repo, {"folder-to-file": "c\n"})
    (repo / "file-to-link").unlink()
    (repo / "file-to-link").symlink_to("same/a.txt")
    new = _tree(repo)

    with open_git_objects(repo) as objects:
        changes = objects.changes(old, new)
        same = objects.changes(new, new)

    absent = ("000000", "0" * len(old))
    found = {
        (path, *(part for side in (change.old, change.new) for part in _side(side, absent)))
        for path, change in changes.items()
    }
    raw = git(["diff-tree", "-r", "-z", "--raw", "--no-renames", old, new], cwd=repo)
    fields = raw.strip("\0").split("\0")
    expected = set()
    for record, path in zip(fields[::2], fields[1::2], strict=True):
        old_mode, new_mode, old_id, new_id, _ = record.removeprefix(":").split(" ")
        expected.add((path, old_mode, old_id, new_mode, new_id))
    assert found == expected
    assert len(found) == 10
    assert same == {}


def _side(entry, absent: tuple[str, str]) -> tuple[str, str]:
    return absent if entry is None else (entry.mode, entry.object_id)


def test_no_tree_stands_for_an_empty_one(repo: Path) -> None:
    with open_git_objects(repo) as objects:
        assert objects.head_tree() is None
        _write(repo, {"src/a.txt": "a\n"})
        tree = _tree(repo)

        added = objects.changes(None, tree)
        removed = objects.changes(tree, None)

    assert [(path, change.old) for path, change in added.items()] == [("src/a.txt", None)]
    assert [(path, change.new) for path, change in removed.items()] == [("src/a.txt", None)]


def test_entry_is_what_the_tree_holds_at_the_path(repo: Path) -> None:
    _write(repo, {"src/a.txt": "a\n"})
    tree = _tree(repo)

    with open_git_objects(repo) as objects:
        entry = objects.entry(tree, "src/a.txt")
        folder = objects.entry(tree, "src")
        absent = [objects.entry(tree, path) for path in ("b", "src/b", "src/a.txt/b")]

    assert entry is not None and entry.is_content
    assert entry.object_id == git(["rev-parse", ":src/a.txt"], cwd=repo)
    assert folder is not None and folder.is_tree
    assert absent == [None, None, None]


def test_missing_objects_are_reported(repo: Path) -> None:
    missing = "1" * 40
    with open_git_objects(repo) as objects:
        assert not objects.has(missing)
        with pytest.raises(WorktreeError, match="missing"):
            objects.changes(None, missing)
        with pytest.raises(WorktreeError, match="missing"):
            list(objects.blobs([missing]))


def test_many_and_large_files_are_read_without_blocking(repo: Path) -> None:
    """More requests and more content than the pipes to and from Git hold."""
    _write(repo, {f"many/{number}.txt": f"{number}\n" for number in range(300)})
    _write(repo, {f"large/{number}.txt": str(number) * 300_000 for number in range(3)})
    tree = _tree(repo)

    with open_git_objects(repo) as objects:
        changes = objects.changes(None, tree)
        ids = {change.new.object_id: path for path, change in changes.items() if change.new}
        contents = {ids[object_id]: content for object_id, content in objects.blobs(ids)}

    assert len(contents) == 303
    assert all(content == (repo / path).read_bytes() for path, content in contents.items())
