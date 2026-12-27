"""Keep a worktree's snapshot index between captures.

A snapshot starts from an index of its own. When that index is empty of file
times, ``git add -u`` reads and hashes every tracked file, which takes most of
the capture in a large repository. An index kept from the previous capture lets
Git read only the files that changed.

The result must be the tree a fresh index gives. Two things could break that:

- Git trusts a file's size, times and inode, and may compare times only to the
  second. So every file whose inode changed since the index was taken is read
  again, whatever Git thinks of it. A program can restore a file's modification
  time but not its change time. The options below stop repository config from
  loosening Git's own check, which still catches an older file moved into place.
- Attributes and config decide what Git stores for an unedited file, such as its
  line endings. An index is reused only while all of those are unchanged.

One edit can still be missed: a write through a memory map moves no file time
until it is flushed. ``git status`` misses it too, and the final capture runs
after the writer has exited.

The index lives in server memory. An agent can write to its worktree and
perhaps to the repository's Git directory, so neither may hold it.
"""

from __future__ import annotations

import hashlib
import os
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Protocol

from orchestrator.git.errors import GitCommandError

FileIdentity = tuple[int, ...] | None

# Below this size a fresh index costs less than checking a kept one.
DEFAULT_MIN_INDEX_BYTES = 64 * 1024
DEFAULT_MAX_WORKTREES = 4
# Allows for coarse file system clocks when asking what changed since an index.
_CHANGE_MARGIN_NS = 2_000_000_000

_STRICT_INDEX_OPTIONS = [
    option
    for setting in (
        "core.trustctime=true",
        "core.checkStat=default",
        "core.ignoreStat=false",
        "core.fsmonitor=false",
        "core.splitIndex=false",
        "core.untrackedCache=false",
    )
    for option in ("-c", setting)
]


class IndexGit(Protocol):
    """Run one Git command in the worktree against the snapshot's own index."""

    def __call__(self, args: list[str], stdin: bytes = b"") -> bytes: ...


@dataclass(frozen=True)
class _ConversionConfig:
    """The Git config in force, and the files outside the tree that shape content."""

    digest: str
    files: frozenset[Path]


@dataclass(frozen=True)
class _KeptIndex:
    content: bytes
    taken_ns: int
    config_digest: str
    rule_files: Mapping[Path, FileIdentity]
    committed_rules: frozenset[bytes]


class SnapshotIndexCache:
    """Recent snapshot indexes by worktree. Safe to share between threads."""

    def __init__(
        self,
        *,
        min_index_bytes: int = DEFAULT_MIN_INDEX_BYTES,
        max_worktrees: int = DEFAULT_MAX_WORKTREES,
    ) -> None:
        self._min_index_bytes = min_index_bytes
        self._max_worktrees = max_worktrees
        self._lock = Lock()
        self._kept: OrderedDict[Path, _KeptIndex] = OrderedDict()
        self.reuses = 0

    def stage_tracked_files(self, worktree: Path, index_path: Path, git: IndexGit) -> None:
        """Do what ``read-tree HEAD`` and ``add -u`` do, reading fewer files."""
        key = worktree.resolve()
        # Taken, not read: whatever goes wrong below, the next capture is fresh.
        with self._lock:
            kept = self._kept.pop(key, None)
        config: _ConversionConfig | None = None
        if kept is not None:
            config = _conversion_config(worktree, git)
            if (
                config is None
                or config.digest != kept.config_digest
                or not _restore(kept, index_path, git)
            ):
                kept = None
        if kept is None:
            index_path.unlink(missing_ok=True)
            git(["read-tree", "HEAD"])
            if index_path.stat().st_size < self._min_index_bytes:
                git(["add", "-u"])
                return
            config = config or _conversion_config(worktree, git)
        if config is None:
            git(["add", "-u"])
            return

        # Git has just written this file, so its time comes from the file system's
        # clock and is earlier than any of the reads below.
        taken_ns = index_path.stat().st_ctime_ns
        entries = [entry for entry in git(["ls-files", "--stage", "-z"]).split(b"\0") if entry]
        attribute_files, committed_rules = _attribute_sources(worktree, entries)
        rule_files = config.files | attribute_files
        if kept is not None:
            rule_files |= kept.rule_files.keys()
        before = {path: _file_identity(path) for path in rule_files}
        if kept is not None:
            if (
                kept.committed_rules != committed_rules
                or not kept.rule_files.items() <= before.items()
            ):
                # Nothing is kept now, so this second attempt starts fresh.
                self.stage_tracked_files(worktree, index_path, git)
                return
            _forget_changed_files(worktree, entries, kept.taken_ns, git)
            self.reuses += 1
        watched = {path: _nearest_identity(path) for path in rule_files}
        git([*_STRICT_INDEX_OPTIONS, "add", "-u"])
        # A rule that changed while Git was reading may have shaped any file. One
        # that came and went shows only in the directory it was in.
        if all(_nearest_identity(path) == identity for path, identity in watched.items()):
            self._keep(
                key,
                _KeptIndex(
                    content=index_path.read_bytes(),
                    taken_ns=taken_ns,
                    config_digest=config.digest,
                    rule_files=before,
                    committed_rules=committed_rules,
                ),
            )

    def _keep(self, key: Path, index: _KeptIndex) -> None:
        with self._lock:
            self._kept[key] = index
            self._kept.move_to_end(key)
            while len(self._kept) > self._max_worktrees:
                self._kept.popitem(last=False)


def _restore(kept: _KeptIndex, index_path: Path, git: IndexGit) -> bool:
    """Put the kept index back and move it to HEAD; False leaves the caller to start fresh."""
    index_path.write_bytes(kept.content)
    try:
        git([*_STRICT_INDEX_OPTIONS, "read-tree", "--reset", "HEAD"])
    except GitCommandError:
        return False
    return True


def _forget_changed_files(
    worktree: Path, entries: list[bytes], since_ns: int, git: IndexGit
) -> None:
    """Drop what the index knows about files changed since then, so Git reads them again."""
    root = os.fsencode(worktree)
    changed: list[bytes] = []
    for entry in entries:
        try:
            found = os.lstat(os.path.join(root, entry.partition(b"\t")[2]))
        except OSError:
            continue  # Missing files need no reading; Git records them as deleted.
        if found.st_ctime_ns >= since_ns - _CHANGE_MARGIN_NS:
            changed.append(entry)
    if changed:
        # Entries written this way carry no file times.
        git(
            [*_STRICT_INDEX_OPTIONS, "update-index", "-z", "--index-info"],
            b"".join(entry + b"\0" for entry in changed),
        )


def _conversion_config(worktree: Path, git: IndexGit) -> _ConversionConfig | None:
    """Read the config, or return None when this repository cannot use a kept index."""
    if not (worktree / ".git").exists():
        return None  # Not the top of the checkout, so tracked paths are not relative to it.
    try:
        listing = git(["config", "--list", "--show-scope", "--show-origin", "-z"])
    except GitCommandError:
        return None
    user_config = Path(os.environ.get("XDG_CONFIG_HOME") or "~/.config").expanduser()
    files = {user_config / "git" / "attributes"}
    has_repository_config = False
    fields = listing.split(b"\0")
    for scope, origin, setting in zip(fields[0::3], fields[1::3], fields[2::3], strict=False):
        name, _, value = setting.partition(b"\n")
        in_repository = scope in {b"local", b"worktree"}
        if name == b"attr.tree" or (in_repository and name.startswith(b"filter.")):
            # Attributes from a ref, or a program the repository names: either
            # can change what Git stores with no file here changing.
            return None
        if name == b"core.attributesfile":
            files.add(worktree / Path(os.fsdecode(value)).expanduser())
        if origin.startswith(b"file:"):
            config_file = worktree / os.fsdecode(origin.removeprefix(b"file:"))
            files.add(config_file)
            if in_repository:
                files.add(config_file.parent / "info" / "attributes")
                has_repository_config = True
            elif scope != b"global":
                files.add(config_file.with_name("gitattributes"))
    if not has_repository_config:
        return None
    return _ConversionConfig(hashlib.sha256(listing).hexdigest(), frozenset(files))


def _attribute_sources(worktree: Path, entries: list[bytes]) -> tuple[set[Path], frozenset[bytes]]:
    """Find where attributes for tracked files come from.

    The first result is every place in the checkout where a ``.gitattributes``
    would affect a tracked file. The second is the committed ones with their
    object ids, because Git falls back to those when the file is missing.
    """
    directories = {b""}
    committed: set[bytes] = set()
    for entry in entries:
        directory, _, name = entry.partition(b"\t")[2].rpartition(b"/")
        if name == b".gitattributes":
            committed.add(entry)
        while directory not in directories:
            directories.add(directory)
            directory = directory.rpartition(b"/")[0]
    return (
        {worktree / os.fsdecode(directory) / ".gitattributes" for directory in directories},
        frozenset(committed),
    )


def _file_identity(path: Path) -> FileIdentity:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return (
        found.st_dev,
        found.st_ino,
        found.st_mode,
        found.st_size,
        found.st_mtime_ns,
        found.st_ctime_ns,
    )


def _nearest_identity(path: Path) -> FileIdentity:
    """Identify a file or, while it is missing, the closest directory above it."""
    identity = _file_identity(path)
    while identity is None and path != path.parent:
        path = path.parent
        identity = _file_identity(path)
    return identity
