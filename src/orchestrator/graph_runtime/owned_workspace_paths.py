"""Stable, trusted locations for disposable workspaces with durable owners."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Literal

from orchestrator.graph_runtime.errors import ProcessQuiescenceError

_WORKSPACE_PREFIX = "orchestrator-submission-gate-"
_MARKER = ".task-world-workspace-owner"
WorkspaceKind = Literal["semantic", "gate", "check"]


def _workspace_prefix(kind: WorkspaceKind) -> str:
    return "orchestrator-check-snapshot-" if kind == "check" else _WORKSPACE_PREFIX


def _marker_content(ownership_id: str, kind: WorkspaceKind) -> bytes:
    return json.dumps(
        {"version": 1, "kind": kind, "ownership_id": ownership_id},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def create_owned_workspace_root(ownership_id: str, *, kind: WorkspaceKind) -> Path:
    """Allocate a private workspace and bind it to its durable owner before Git."""
    root = Path(tempfile.mkdtemp(prefix=_workspace_prefix(kind), dir=Path("/tmp").resolve()))
    fd = os.open(root / _MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as marker:
        marker.write(_marker_content(ownership_id, kind))
        marker.flush()
        os.fsync(marker.fileno())
    return root


def owned_workspace_paths(
    workspace_root: str, checkout: str, *, ownership_id: str, kind: WorkspaceKind
) -> tuple[Path, Path]:
    """Require the exact workspace path and its private durable-owner marker."""
    root = Path(workspace_root)
    snapshot = Path(checkout)
    trusted_root = Path("/tmp").resolve()
    prefix = _workspace_prefix(kind)
    if (
        not root.is_absolute()
        or root.parent not in {Path("/tmp"), trusted_root}
        or not root.name.startswith(prefix)
        or len(root.name) <= len(prefix)
        or snapshot != root / "snapshot"
        or root.is_symlink()
        or snapshot.is_symlink()
    ):
        raise ProcessQuiescenceError(f"durable {kind} workspace identity is invalid")
    resolved_root = root.resolve()
    resolved_checkout = snapshot.resolve()
    if resolved_root.parent != trusted_root or resolved_checkout != resolved_root / "snapshot":
        raise ProcessQuiescenceError(f"durable {kind} workspace identity is invalid")
    try:
        root_stat = resolved_root.lstat()
        if (
            not stat.S_ISDIR(root_stat.st_mode)
            or root_stat.st_uid != os.getuid()
            or root_stat.st_mode & 0o077
        ):
            raise ProcessQuiescenceError(f"durable {kind} workspace identity is invalid")
        try:
            fd = os.open(
                resolved_root / _MARKER,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            )
        except FileNotFoundError as exc:
            raise ProcessQuiescenceError(
                f"durable {kind} workspace identity is invalid: missing owner marker for "
                f"{ownership_id}"
            ) from exc
        try:
            marker_stat = os.fstat(fd)
            if (
                not stat.S_ISREG(marker_stat.st_mode)
                or marker_stat.st_uid != os.getuid()
                or marker_stat.st_nlink != 1
                or marker_stat.st_mode & 0o077
                or os.read(fd, 1024) != _marker_content(ownership_id, kind)
            ):
                raise ProcessQuiescenceError(f"durable {kind} workspace identity is invalid")
        finally:
            os.close(fd)
    except OSError as exc:
        raise ProcessQuiescenceError(f"durable {kind} workspace identity is invalid") from exc
    return resolved_root, resolved_checkout


def remove_unstarted_owned_workspace(root: Path, ownership_id: str, *, kind: WorkspaceKind) -> None:
    """Remove only the fresh workspace whose owner marker still matches."""
    checked, _ = owned_workspace_paths(
        str(root), str(root / "snapshot"), ownership_id=ownership_id, kind=kind
    )
    shutil.rmtree(checked)
