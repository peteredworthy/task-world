"""No-follow filesystem primitives for process-external ownership records."""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path


def _open_canonical_directory(path: Path) -> int:
    """Walk a canonical directory without following substituted components."""
    canonical = path.resolve()
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in canonical.parts[1:]:
            next_descriptor = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            os.close(descriptor)
            descriptor = next_descriptor
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _open_record_directory(path: Path, *, create: bool) -> int:
    parent = path.parent
    root = _open_canonical_directory(parent.parent)
    try:
        if create:
            try:
                os.mkdir(parent.name, 0o700, dir_fd=root)
            except FileExistsError:
                pass
        return os.open(parent.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
    finally:
        os.close(root)


def ensure_coordination_directory(root: Path, name: str) -> Path:
    placeholder = root / name / "record"
    descriptor = _open_record_directory(placeholder, create=True)
    os.close(descriptor)
    return root.resolve() / name


def open_process_lock_file(path: Path, *, create_parent: bool) -> int:
    """Open a stable lock without following the lock or coordination directory."""
    directory = (
        _open_record_directory(path, create=True)
        if create_parent
        else _open_canonical_directory(path.parent)
    )
    try:
        flags = os.O_RDWR | os.O_NOFOLLOW
        # Elect one creator. Concurrent first opens must all lock the inode it published.
        try:
            descriptor = os.open(path.name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        except FileExistsError:
            descriptor = os.open(path.name, flags, dir_fd=directory)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise OSError("coordination lock is not a regular file")
        return descriptor
    finally:
        os.close(directory)


def read_coordination_record(path: Path) -> str:
    directory = _open_record_directory(path, create=False)
    try:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise OSError("coordination record is not a regular file")
            with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                descriptor = -1
                return stream.read()
        finally:
            if descriptor >= 0:
                os.close(descriptor)
    finally:
        os.close(directory)


def coordination_file_exists(path: Path) -> bool:
    """Inspect a lock without following its leaf or coordination directory."""
    try:
        directory = _open_record_directory(path, create=False)
    except FileNotFoundError:
        return False
    try:
        try:
            item = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(item.st_mode):
            raise OSError("coordination lock is not a regular file")
        return True
    finally:
        os.close(directory)


def write_coordination_record(path: Path, value: str, *, exclusive: bool) -> None:
    """Write through a new file; never follow or truncate an existing target."""
    directory = _open_record_directory(path, create=True)
    temporary = f".{path.name}.{secrets.token_hex(8)}.tmp"
    try:
        try:
            current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if current is not None and (exclusive or not stat.S_ISREG(current.st_mode)):
            raise FileExistsError(f"unsafe or occupied coordination record: {path}")
        if current is None and not exclusive:
            raise FileNotFoundError(f"coordination record disappeared: {path}")
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(value)
        # Existing targets are replaced, never opened for writing. A raced
        # symlink cannot redirect this write to its target.
        if exclusive:
            os.link(
                temporary,
                path.name,
                src_dir_fd=directory,
                dst_dir_fd=directory,
                follow_symlinks=False,
            )
            os.unlink(temporary, dir_fd=directory)
        else:
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
        os.close(directory)


def unlink_coordination_record(path: Path) -> None:
    directory = _open_record_directory(path, create=False)
    try:
        item = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(item.st_mode):
            raise OSError("coordination record is not a regular file")
        os.unlink(path.name, dir_fd=directory)
    finally:
        os.close(directory)
