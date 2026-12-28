"""Read Git objects and compare trees through one Git process.

``git cat-file --batch`` answers any number of reads, one after another, so what to
read next can depend on the last answer. That lets one process walk two trees, look
up paths and read files. Separate Git commands would each need a process.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from threading import Timer
from typing import IO

from orchestrator.git.errors import WorktreeError
from orchestrator.git.process import git_command

READ_TIMEOUT_SECONDS = 300
_EXIT_TIMEOUT_SECONDS = 5
# Requests sent before reading the answers. They have to fit in a pipe, or Git and
# this process could each wait for the other to read.
_MAX_PENDING = 64

_TREE_MODE = "040000"
_LINK_MODE = "120000"
_SUBMODULE_MODE = "160000"


@dataclass(frozen=True)
class TreeEntry:
    """What a tree holds under one name. The mode has six digits, as ``ls-tree`` prints it."""

    mode: str
    object_id: str

    @property
    def is_tree(self) -> bool:
        return self.mode == _TREE_MODE

    @property
    def is_link(self) -> bool:
        return self.mode == _LINK_MODE

    @property
    def is_content(self) -> bool:
        """Whether this is a file or a link, and not a tree or a submodule."""
        return self.mode not in {_TREE_MODE, _SUBMODULE_MODE}


@dataclass(frozen=True)
class AddedCommit:
    """A commit that one branch has and another does not."""

    commit_id: str
    parents: tuple[str, ...]


@dataclass(frozen=True)
class TreeChange:
    """One path that two trees hold differently. A side without the path is None."""

    old: TreeEntry | None
    new: TreeEntry | None


class GitObjects:
    """The objects of one repository. Use it as a context manager, from one thread.

    Git starts with the first read, so no process runs when there is nothing to read.
    ``env`` must turn replacement objects off: they are defined by refs that an agent
    can write, and what a tree really holds is the question here.
    """

    def __init__(self, worktree: Path, env: dict[str, str], executable: str) -> None:
        self._worktree = worktree
        self._env = env
        self._executable = executable
        self._process: subprocess.Popen[bytes] | None = None
        self._timer: Timer | None = None
        self._trees: dict[str, dict[str, TreeEntry]] = {}

    def __enter__(self) -> GitObjects:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if self._timer is not None:
            self._timer.cancel()
        if self._process is None:
            return
        if exc_type is not None:
            self._process.kill()
        try:
            # Without input Git exits by itself.
            self._process.communicate(timeout=_EXIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.communicate()

    def head_tree(self) -> str | None:
        """Return the tree of the checked-out commit, or None before the first commit."""
        return self.commit_tree("HEAD")

    def commit_tree(self, commit: str) -> str | None:
        """Return a commit's tree, or None if there is no such commit."""
        ((_, found),) = self._ask([f"{commit}^{{tree}}"])
        return None if found is None else found[0]

    def added_commits(self, new: str, known: str) -> tuple[AddedCommit, ...]:
        """Return the commits reachable from ``new`` and not from ``known``, parents first.

        This is the one read here that takes a Git process of its own.
        """
        # A grafts file hides commits as a replacement does, and is written as easily.
        env = {**self._env, "GIT_GRAFT_FILE": os.devnull}
        arguments = ("rev-list", "--parents", "--topo-order", "--reverse", new, f"^{known}", "--")
        try:
            listed = subprocess.run(
                git_command(self._worktree, *arguments, executable=self._executable),
                close_fds=False,
                capture_output=True,
                text=True,
                timeout=READ_TIMEOUT_SECONDS,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WorktreeError(f"Failed to list the commits of {new}: {exc}") from exc
        if listed.returncode != 0:
            raise WorktreeError(f"Failed to list the commits of {new}: {listed.stderr}")
        lines = [line.split() for line in listed.stdout.splitlines()]
        return tuple(AddedCommit(line[0], tuple(line[1:])) for line in lines)

    def blobs(self, object_ids: Iterable[str]) -> Iterator[tuple[str, bytes]]:
        """Yield each blob's ID and content. Take all of them before the next read."""
        for object_id, found in self._ask(object_ids):
            if found is None:
                raise WorktreeError(f"Git object {object_id} is missing")
            yield object_id, found[1]

    def has(self, object_id: str) -> bool:
        ((_, found),) = self._ask([object_id])
        return found is not None

    def entry(self, tree: str, path: str) -> TreeEntry | None:
        """Return what a tree holds at a path, or None if it holds nothing there."""
        found: TreeEntry | None = TreeEntry(_TREE_MODE, tree)
        for name in path.split("/"):
            if found is None or not found.is_tree:
                return None
            found = self._tree(found.object_id).get(name)
        return found

    def changes(self, old: str | None, new: str | None) -> dict[str, TreeChange]:
        """Return every file, link and submodule that differs, reading only trees that do.

        None stands for an empty tree.
        """
        changes: dict[str, TreeChange] = {}

        def compare(folder: str, old_tree: str | None, new_tree: str | None) -> None:
            old_entries = self._tree(old_tree) if old_tree is not None else {}
            new_entries = self._tree(new_tree) if new_tree is not None else {}
            for name in sorted(old_entries.keys() | new_entries.keys()):
                before, after = old_entries.get(name), new_entries.get(name)
                if before == after:
                    continue
                trees = [
                    side.object_id if side is not None and side.is_tree else None
                    for side in (before, after)
                ]
                if any(trees):
                    compare(f"{folder}{name}/", *trees)
                change = TreeChange(
                    old=None if before is not None and before.is_tree else before,
                    new=None if after is not None and after.is_tree else after,
                )
                if change.old is not None or change.new is not None:
                    changes[f"{folder}{name}"] = change

        if old != new:
            compare("", old, new)
        return changes

    def _tree(self, object_id: str) -> dict[str, TreeEntry]:
        if object_id not in self._trees:
            ((_, found),) = self._ask([object_id])
            if found is None:
                raise WorktreeError(f"Git tree {object_id} is missing")
            self._trees[object_id] = _parse_tree(found[1], id_bytes=len(object_id) // 2)
        return self._trees[object_id]

    def _ask(self, names: Iterable[str]) -> Iterator[tuple[str, tuple[str, bytes] | None]]:
        """Yield each name with its object ID and content, or None if there is no such object."""
        wanted = list(names)
        for start in range(0, len(wanted), _MAX_PENDING):
            requests, answers = self._pipes()
            pending = wanted[start : start + _MAX_PENDING]
            try:
                requests.write("".join(f"{name}\n" for name in pending).encode())
                requests.flush()
            except OSError as exc:
                raise WorktreeError(f"Failed to read Git objects: {exc}") from exc
            for name in pending:
                yield name, _read_answer(answers, name)

    def _pipes(self) -> tuple[IO[bytes], IO[bytes]]:
        if self._process is None:
            try:
                self._process = subprocess.Popen(
                    git_command(self._worktree, "cat-file", "--batch", executable=self._executable),
                    close_fds=False,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=self._env,
                )
            except OSError as exc:
                raise WorktreeError(f"Failed to read Git objects: {exc}") from exc
            # A read from a stopped Git ends at once, so this bounds every read below.
            self._timer = Timer(READ_TIMEOUT_SECONDS, self._process.kill)
            self._timer.daemon = True
            self._timer.start()
        assert self._process.stdin is not None and self._process.stdout is not None
        return self._process.stdin, self._process.stdout


def _read_answer(answers: IO[bytes], name: str) -> tuple[str, bytes] | None:
    header = answers.readline()
    if header == f"{name} missing\n".encode():
        return None
    fields = header.split()
    if len(fields) != 3 or not header.endswith(b"\n"):
        raise WorktreeError(f"Failed to read Git object {name}")
    size = int(fields[2])
    # A newline follows the content.
    content = answers.read(size + 1)
    if len(content) != size + 1:
        raise WorktreeError(f"Git object {name} was cut short")
    return fields[0].decode("ascii"), content[:-1]


def _parse_tree(content: bytes, *, id_bytes: int) -> dict[str, TreeEntry]:
    """Split a tree object, a run of ``<mode> <name>\\0<binary object ID>``."""
    entries: dict[str, TreeEntry] = {}
    position = 0
    while position < len(content):
        space = content.index(b" ", position)
        end = content.index(b"\0", space)
        name = os.fsdecode(content[space + 1 : end])
        position_after = end + 1 + id_bytes
        entries[name] = TreeEntry(
            mode=content[position:space].decode("ascii").zfill(6),
            object_id=content[end + 1 : position_after].hex(),
        )
        position = position_after
    return entries
