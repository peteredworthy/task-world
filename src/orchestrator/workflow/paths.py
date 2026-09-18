"""Safe resolution for files that must remain inside a run worktree."""

from pathlib import Path


class UnsafeWorktreePathError(ValueError):
    """Raised when a path could address a file outside its worktree."""

    def __init__(self, path: str | Path, reason: str) -> None:
        self.path = str(path)
        self.reason = reason
        super().__init__(f"Unsafe worktree path {self.path!r}: {reason}")


def resolve_worktree_path(worktree_path: str | Path, relative_path: str | Path) -> Path:
    """Resolve a worktree-relative path without permitting containment escapes.

    Absolute paths and explicit parent traversal are rejected. Resolving both
    the worktree and candidate also detects existing symlinks whose targets are
    outside the worktree, including broken links aimed outside it.
    """
    candidate = Path(relative_path)
    if candidate.is_absolute():
        raise UnsafeWorktreePathError(relative_path, "absolute paths are not allowed")
    if ".." in candidate.parts:
        raise UnsafeWorktreePathError(relative_path, "parent traversal is not allowed")

    try:
        worktree = Path(worktree_path).resolve(strict=False)
        resolved = (worktree / candidate).resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise UnsafeWorktreePathError(relative_path, "path could not be resolved safely") from exc

    if not resolved.is_relative_to(worktree):
        raise UnsafeWorktreePathError(relative_path, "resolved path escapes the worktree")
    return resolved
