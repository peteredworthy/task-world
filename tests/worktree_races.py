"""Make a Git command meet another worktree that vanishes, or that stays unreadable.

Every ``git worktree`` command reads the ``commondir`` file of each linked
worktree first, and dies if it cannot.
"""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from tests.git_repositories import git


def registered_worktrees(repo: Path) -> set[Path]:
    return {
        Path(line.removeprefix("worktree ")).resolve()
        for line in git(["worktree", "list", "--porcelain"], cwd=repo).splitlines()
        if line.startswith("worktree ")
    }


@contextmanager
def worktree_removed_while_git_reads_it(
    repo: Path, other: Path, *, when: Callable[[], bool]
) -> Iterator[threading.Event]:
    """Register ``other`` and remove its entry inside a read of it by another Git command.

    Git blocks on a FIFO in the entry until the thread answers, so the removal
    cannot fall before or after the read. Like Git, the removal also takes
    ``.git/worktrees`` when no other entry is left. Reads that start while
    ``when`` is false get the normal answer.
    """
    git(["worktree", "add", "--detach", str(other)], cwd=repo)
    entry = repo / ".git" / "worktrees" / other.name
    common_dir = entry / "commondir"
    answer = common_dir.read_bytes()
    common_dir.unlink()
    os.mkfifo(common_dir)
    removed, stopped = threading.Event(), threading.Event()

    def answer_reads() -> None:
        while not removed.is_set():
            writer = os.open(common_dir, os.O_WRONLY)
            try:
                if stopped.is_set():
                    return
                if when():
                    shutil.rmtree(entry)
                    with suppress(OSError):
                        entry.parent.rmdir()
                    removed.set()
                else:
                    # The next reader needs its own FIFO, or it could share this one.
                    common_dir.unlink()
                    os.mkfifo(common_dir)
                os.write(writer, answer)
            finally:
                os.close(writer)

    thread = threading.Thread(target=answer_reads, daemon=True)
    thread.start()
    try:
        yield removed
    finally:
        stopped.set()
        if not removed.is_set():
            os.close(os.open(common_dir, os.O_RDONLY | os.O_NONBLOCK))
        thread.join(timeout=5)


@contextmanager
def unreadable_worktree(repo: Path, other: Path) -> Iterator[None]:
    """Register ``other`` with an entry that no Git command can read until the block ends."""
    git(["worktree", "add", "--detach", str(other)], cwd=repo)
    common_dir = repo / ".git" / "worktrees" / other.name / "commondir"
    answer = common_dir.read_bytes()
    common_dir.write_bytes(b"")
    try:
        yield
    finally:
        common_dir.write_bytes(answer)
