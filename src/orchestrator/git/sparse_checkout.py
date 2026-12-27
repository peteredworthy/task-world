"""Build snapshot indexes that sparse checkout cannot distort.

With ``core.sparseCheckout`` on, ``git add`` passes over every path outside the
sparse patterns. An edit or a deletion there is skipped without a word, a new
file is refused, and ``git rm --cached`` keeps the path it was asked to drop. An
agent can write that config, so a snapshot index is always built with it off.

The files that a sparse checkout left off the disk would then look deleted. The
checkout's own index marks them (skip-worktree), which is how ``git status``
knows better, so a snapshot index is given the same entries and marks. That has
to happen before anything is staged: a left-out ``.gitattributes`` still decides
how Git stores the files that are present.

It follows that taking a file off the disk with ``git sparse-checkout`` does not
delete it from a snapshot. ``git status`` and a commit treat it the same way.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

# Repository config can have Git treat a left-out file as absent even when it is on
# disk. Commands that use the checkout's own index need this to see such a file.
NOTICE_LEFT_OUT_FILES_ON_DISK = ("-c", "sparse.expectFilesOutsideOfPatterns=false")

# Run Git in a directory with these arguments, environment and standard input.
RunGitBytes = Callable[[Path, list[str], dict[str, str], bytes], bytes]


@dataclass(frozen=True)
class LeftOutFiles:
    """Index entries, as ``ls-files --stage`` prints them, for files not on disk."""

    checkout: Path
    entries: tuple[bytes, ...]


def without_sparse_checkout(env: dict[str, str]) -> dict[str, str]:
    """Return an environment in which Git ignores the repository's sparse settings."""
    first = int(env.get("GIT_CONFIG_COUNT") or 0)
    settings = ("core.sparseCheckout", "index.sparse")
    overrides = {"GIT_CONFIG_COUNT": str(first + len(settings))}
    for number, name in enumerate(settings, start=first):
        overrides[f"GIT_CONFIG_KEY_{number}"] = name
        overrides[f"GIT_CONFIG_VALUE_{number}"] = "false"
    return {**env, **overrides}


def files_left_out(worktree: Path, env: dict[str, str], run: RunGitBytes) -> LeftOutFiles:
    """List the files that a sparse checkout left off the disk.

    ``env`` must select the checkout's own index. Outside a sparse checkout the
    list is empty: there, a mark on a missing file does not explain its absence.
    """
    if not _may_have_patterns(worktree):
        return LeftOutFiles(worktree, ())
    setting = ["config", "--type=bool", "--default=false", "core.sparseCheckout"]
    if run(worktree, setting, env, b"").strip() != b"true":
        return LeftOutFiles(worktree, ())
    top = run(worktree, ["rev-parse", "--show-toplevel"], env, b"").removesuffix(b"\n")
    checkout = Path(os.fsdecode(top))
    listing = run(checkout, ["ls-files", "--stage", "-t", "-z"], env, b"")
    marked = [item.removeprefix(b"S ") for item in listing.split(b"\0") if item.startswith(b"S ")]
    return LeftOutFiles(
        checkout,
        tuple(entry for entry in marked if not os.path.lexists(os.path.join(top, _path(entry)))),
    )


def carry_left_out_files(files: LeftOutFiles, env: dict[str, str], run: RunGitBytes) -> None:
    """Put the files in the index that ``env`` selects, marked so that Git leaves them alone."""
    if not files.entries:
        return
    entries = b"".join(entry + b"\0" for entry in files.entries)
    paths = b"".join(_path(entry) + b"\0" for entry in files.entries)
    run(files.checkout, ["update-index", "-z", "--index-info"], env, entries)
    run(files.checkout, ["update-index", "--skip-worktree", "-z", "--stdin"], env, paths)


def _may_have_patterns(worktree: Path) -> bool:
    """Look for the patterns file, without which Git calls a checkout not sparse.

    This saves a Git process in every capture of an ordinary repository.
    """
    link = worktree / ".git"
    try:
        # In a linked worktree this is a file that names the directory.
        git_dir = link if link.is_dir() else worktree / os.fsdecode(_named_git_dir(link))
    except OSError:
        return True  # Not the top of the checkout, so leave it to Git.
    return (git_dir / "info" / "sparse-checkout").exists()


def _named_git_dir(link: Path) -> bytes:
    return link.read_bytes().removeprefix(b"gitdir: ").rstrip(b"\n")


def _path(entry: bytes) -> bytes:
    return entry.partition(b"\t")[2]
