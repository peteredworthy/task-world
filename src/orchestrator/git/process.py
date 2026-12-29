"""Start Git commands without copying the calling process, and repeat those that met a race."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from time import sleep
from typing import TypeVar

_Output = TypeVar("_Output", str, bytes)
_WORKTREE_COMMAND_RETRY_DELAYS_SECONDS = (0.05, 0.1, 0.2, 0.4)
_GIT_DIED = 128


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


def run_worktree_command(
    attempt: Callable[[], subprocess.CompletedProcess[_Output]],
    *,
    may_repeat: Callable[[], bool] = lambda: True,
    wait: Callable[[float], None] = sleep,
) -> subprocess.CompletedProcess[_Output]:
    """Run ``git worktree`` again after a failure that may have been a race.

    Every such command except ``prune`` first reads the entry of each worktree in
    the repository, and dies if another gate, check, run or person adds or removes
    one at that moment. That failure is gone on a later attempt. Any other failure
    is still there on the last attempt, whose result is returned for the caller to
    refuse. A removal that fails after it began exits with another code and is not
    repeated, so the caller gets Git's reason for it.

    ``attempt`` runs the command once without raising for its exit code. Pass
    ``checkout_never_began`` as ``may_repeat`` for ``git worktree add``.
    """
    return _repeat_while(
        lambda result: result.returncode == _GIT_DIED and may_repeat(), attempt, wait
    )


def run_branch_command(
    attempt: Callable[[], subprocess.CompletedProcess[str]],
    *,
    wait: Callable[[float], None] = sleep,
) -> subprocess.CompletedProcess[str]:
    """Run ``git checkout <branch>`` or ``git branch -f`` again after the same race.

    They read the entry of each worktree to refuse a branch that another one uses,
    and die there before they change anything. The exit code does not tell that
    apart: Git uses the same one for the refusal itself, for a lock that another
    process holds, and for a filter that fails when files have already changed.
    Those are returned at once.
    """
    return _repeat_while(_died_reading_worktrees, attempt, wait)


def _died_reading_worktrees(result: subprocess.CompletedProcess[str]) -> bool:
    """Tell whether Git's last line names the entries. It translates words, not paths."""
    last_line = result.stderr.rstrip().rpartition("\n")[2]
    return result.returncode == _GIT_DIED and ".git/worktrees" in last_line


def _repeat_while(
    met_a_race: Callable[[subprocess.CompletedProcess[_Output]], bool],
    attempt: Callable[[], subprocess.CompletedProcess[_Output]],
    wait: Callable[[float], None],
) -> subprocess.CompletedProcess[_Output]:
    result = attempt()
    for delay in _WORKTREE_COMMAND_RETRY_DELAYS_SECONDS:
        if not met_a_race(result):
            break
        wait(delay)
        result = attempt()
    return result


def checkout_never_began(checkout: Path) -> bool:
    """Tell whether a failed ``git worktree add`` stopped before it began its checkout.

    A checkout can start repository filters that outlive it. The caller must have
    made ``checkout`` as an empty directory: Git deletes it if it fails after it
    began, and leaves it empty if it died while it read the other worktrees.
    """
    return checkout.is_dir() and not any(checkout.iterdir())
