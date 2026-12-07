"""Verify the point-in-time contents of a newly materialized Git snapshot."""

from __future__ import annotations

import hashlib
import os
import selectors
import stat
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Any

MAX_TREE_LISTING_BYTES = 128 * 1024 * 1024
MAX_TREE_LISTING_ITEMS = 1_000_000
MAX_UNTRACKED_LISTING_BYTES = 256 * 1024


class SnapshotCheckoutError(ValueError):
    """A prepared checkout cannot be verified against its accepted snapshot."""


def verify_snapshot_checkout(
    checkout: Path,
    *,
    expected_commit_sha: str,
    expected_tree_sha: str,
    deadline: float | None = None,
    allowed_generated_roots: tuple[str, ...] = (),
) -> None:
    """Compare ordinary files and tracked raw bytes/modes to accepted objects.

    The temporary index detects ordinary untracked files without invoking clean
    filters. This point-in-time check does not pin ignored paths, caches, later
    writes, or detached subprocesses. Checkout transformations that change raw
    tracked bytes, including smudge filters and CRLF conversion, are rejected.
    """
    if len(expected_commit_sha) not in (40, 64) or any(
        char not in "0123456789abcdef" for char in expected_commit_sha
    ):
        raise SnapshotCheckoutError("accepted snapshot commit identity is invalid")
    deadline = deadline if deadline is not None else perf_counter() + 30.0
    environment = snapshot_git_environment()
    excluded_roots: list[str] = []
    for root in allowed_generated_roots:
        parts = Path(root).parts
        if not parts or Path(root).is_absolute() or any(part in {".", ".."} for part in parts):
            raise SnapshotCheckoutError("invalid generated-output exclusion")
        excluded_roots.append(f":(top,exclude,literal){root}")
    try:
        identity = subprocess.run(
            snapshot_git_command(
                "rev-parse", "--verify", f"{expected_commit_sha}^{{commit}}^{{tree}}"
            ),
            cwd=checkout,
            capture_output=True,
            text=True,
            env=environment,
            timeout=_remaining(deadline),
            check=False,
        )
        if identity.returncode or identity.stdout.strip() != expected_tree_sha:
            raise SnapshotCheckoutError("prepared checkout has an invalid accepted snapshot tree")
        with tempfile.TemporaryDirectory(prefix="orchestrator-check-index-") as temporary:
            indexed_environment = {
                **environment,
                "GIT_INDEX_FILE": str(Path(temporary) / "index"),
            }
            result = subprocess.run(
                snapshot_git_command("read-tree", expected_commit_sha),
                cwd=checkout,
                capture_output=True,
                env=indexed_environment,
                timeout=_remaining(deadline),
                check=False,
            )
            if result.returncode:
                raise SnapshotCheckoutError("could not read the accepted snapshot tree")

            def reject_untracked(_entry: bytes) -> None:
                raise SnapshotCheckoutError("prepared checkout contains an untracked source file")

            read_snapshot_git_records(
                checkout,
                (
                    "ls-files",
                    "--others",
                    "--exclude-standard",
                    "-z",
                    "--",
                    ":(top)**",
                    *excluded_roots,
                ),
                indexed_environment,
                deadline,
                max_bytes=MAX_UNTRACKED_LISTING_BYTES,
                max_items=MAX_TREE_LISTING_ITEMS,
                consume=reject_untracked,
            )
        directory_fd = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY)
        try:
            read_snapshot_git_records(
                checkout,
                ("ls-tree", "-r", "-z", "--full-tree", expected_commit_sha),
                environment,
                deadline,
                max_bytes=MAX_TREE_LISTING_BYTES,
                max_items=MAX_TREE_LISTING_ITEMS,
                consume=lambda entry: _verify_tree_entry(
                    directory_fd, entry, len(expected_commit_sha), deadline
                ),
            )
        finally:
            os.close(directory_fd)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SnapshotCheckoutError(f"could not verify prepared checkout: {exc}") from exc


def snapshot_git_environment() -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1",
        }
    )
    return environment


def snapshot_git_command(*args: str) -> list[str]:
    return [
        "git",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.sparseCheckout=false",
        "-c",
        "index.sparse=false",
        "-c",
        "core.splitIndex=false",
        *args,
    ]


def read_snapshot_git_records(
    checkout: Path,
    args: tuple[str, ...],
    environment: dict[str, str],
    deadline: float,
    *,
    max_bytes: int,
    max_items: int,
    consume: Callable[[bytes], None],
) -> None:
    """Stream bounded NUL-delimited output under one deadline."""
    with tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(
            snapshot_git_command(*args),
            cwd=checkout,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=environment,
        )
        assert process.stdout is not None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                total_bytes = 0
                total_items = 0
                pending = b""
                while True:
                    if not selector.select(_remaining(deadline)):
                        raise SnapshotCheckoutError("prepared snapshot verification timed out")
                    chunk = os.read(process.stdout.fileno(), 8192)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise SnapshotCheckoutError(
                            "snapshot file listing exceeds the verification limit"
                        )
                    pending += chunk
                    while b"\0" in pending:
                        entry, pending = pending.split(b"\0", 1)
                        total_items += 1
                        if total_items > max_items:
                            raise SnapshotCheckoutError(
                                "snapshot file listing has too many entries"
                            )
                        consume(entry)
                if pending:
                    raise SnapshotCheckoutError("snapshot file listing is malformed")
            if process.wait(timeout=_remaining(deadline)):
                raise SnapshotCheckoutError("could not inspect the prepared snapshot files")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()


def _verify_tree_entry(root_fd: int, entry: bytes, oid_length: int, deadline: float) -> None:
    header, separator, relative = entry.partition(b"\t")
    parts = relative.split(b"/")
    fields = header.split(b" ")
    if (
        not separator
        or len(fields) != 3
        or fields[1] != b"blob"
        or fields[0] not in {b"100644", b"100755", b"120000"}
        or len(fields[2]) != oid_length
        or any(not part or part in {b".", b".."} for part in parts)
    ):
        raise SnapshotCheckoutError("accepted snapshot contains an unsupported tree entry")
    _remaining(deadline)
    directory_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            next_fd = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory_fd
            )
            os.close(directory_fd)
            directory_fd = next_fd
        name = parts[-1]
        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if fields[0] == b"120000":
            if not stat.S_ISLNK(info.st_mode):
                raise SnapshotCheckoutError(
                    "prepared checkout differs from accepted snapshot file type"
                )
            content = os.readlink(name, dir_fd=directory_fd)
            assert isinstance(content, bytes)
            digest = _blob_hasher(len(content), oid_length)
            digest.update(content)
        else:
            if not stat.S_ISREG(info.st_mode):
                raise SnapshotCheckoutError(
                    "prepared checkout differs from accepted snapshot file type"
                )
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            try:
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode) or bool(opened.st_mode & stat.S_IXUSR) != (
                    fields[0] == b"100755"
                ):
                    raise SnapshotCheckoutError(
                        "prepared checkout differs from accepted snapshot file mode"
                    )
                digest = _blob_hasher(opened.st_size, oid_length)
                while data := os.read(fd, 1024 * 1024):
                    _remaining(deadline)
                    digest.update(data)
            finally:
                os.close(fd)
        if digest.hexdigest().encode("ascii") != fields[2]:
            raise SnapshotCheckoutError(
                "prepared checkout differs from accepted snapshot file bytes"
            )
    finally:
        os.close(directory_fd)


def _blob_hasher(size: int, oid_length: int) -> Any:
    digest = hashlib.sha1(usedforsecurity=False) if oid_length == 40 else hashlib.sha256()
    digest.update(f"blob {size}\0".encode("ascii"))
    return digest


def _remaining(deadline: float) -> float:
    remaining = deadline - perf_counter()
    if remaining <= 0:
        raise SnapshotCheckoutError("prepared snapshot verification timed out")
    return remaining
