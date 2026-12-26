"""Start Git commands without copying the calling process."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def git_command(cwd: str | Path, *args: str, executable: str | None = None) -> list[str]:
    """Return an argv that runs Git in ``cwd`` without ``subprocess`` having to fork.

    ``subprocess`` uses ``posix_spawn`` only without ``cwd`` and ``close_fds``.
    Forking copies the page tables of the whole server, which costs as much CPU
    as a small Git command. Start the result with ``close_fds=False``. Python's
    descriptors are not inheritable, but on macOS a new pipe is for an instant,
    so keep long commands, such as commits that run hooks, on the forking path.

    A missing directory raises the same ``OSError`` as ``subprocess`` with ``cwd``.
    """
    os.stat(os.path.join(cwd, "."))
    return [executable or shutil.which("git") or "git", "-C", os.fspath(cwd), *args]
