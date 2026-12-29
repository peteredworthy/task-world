"""Branch operations: status, back-merge, merge-back."""

import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from orchestrator.git.errors import (
    BranchNotFoundError,
    BranchSafetyError,
    DirtyWorkingTreeError,
    GitCommandError,
    GitError,
    MergeConflictError,
)
from orchestrator.git.identity import git_commit_environment
from orchestrator.git.process import run_branch_command


def _run_git(
    args: list[str], cwd: Path, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a git command and return the result.

    Raises GitCommandError on non-zero exit.
    """
    cmd = ["git"] + args
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            env=env,
        )
    except subprocess.CalledProcessError as e:
        raise GitCommandError(" ".join(cmd), e.returncode, e.stderr) from e


def _run_git_with_identity(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run a git command that needs an identity, with the default one where Git knows none.

    A merge asks for a committer even when it only stages its result.
    """
    return _run_git(args, cwd, env=git_commit_environment(cwd))


def _run_git_reading_worktrees(args: list[str], cwd: Path) -> None:
    """Run a git command that refuses a branch which another worktree uses."""
    cmd = ["git"] + args
    result = run_branch_command(
        lambda: subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    )
    if result.returncode:
        raise GitCommandError(" ".join(cmd), result.returncode, result.stderr)


def _branch_exists(repo_path: Path, branch: str) -> bool:
    """Check if a branch exists."""
    try:
        subprocess.run(
            ["git", "rev-parse", "--verify", branch],
            cwd=repo_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return True
    except subprocess.CalledProcessError:
        return False


def _get_conflict_files(repo_path: Path) -> list[str]:
    """Get list of files with merge conflicts."""
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        return [f for f in result.stdout.strip().split("\n") if f]
    except subprocess.CalledProcessError:
        return []


@dataclass
class BranchStatus:
    """Status of a run branch relative to its source branch."""

    behind_count: int  # commits on source not in run branch
    ahead_count: int  # commits on run branch not in source
    can_merge_cleanly: bool
    has_conflicts: bool
    predicted_conflict_count: int = 0  # number of files predicted to conflict


@dataclass
class BackMergeResult:
    """Result of a back_merge operation when abort_on_conflict=False."""

    status: str  # "clean" | "conflicts"
    merge_commit_sha: str | None = None
    conflict_files: list[str] = field(default_factory=list[str])
    conflict_count: int = 0


@dataclass
class RevertBackMergeResult:
    """Result of a revert_back_merge operation."""

    reverted_commit: str
    new_head: str


@dataclass
class ParentChildMergeResult:
    """Result of accepting a child run into its parent run branch."""

    status: Literal["clean", "conflicts"]
    parent_branch: str
    child_branch: str
    merge_commit_sha: str | None = None
    conflict_files: list[str] = field(default_factory=list[str])
    conflict_count: int = 0


def get_branch_status(repo_path: Path, run_branch: str, source_branch: str) -> BranchStatus:
    """Get the status of a run branch relative to its source branch.

    Args:
        repo_path: Path to the git repository (main repo or worktree)
        run_branch: The run's branch name
        source_branch: The source branch to compare against

    Returns:
        BranchStatus with ahead/behind counts and merge-ability info

    Raises:
        BranchNotFoundError: If either branch doesn't exist
    """
    # Try rev-list directly; it fails if either branch is missing.
    # Only fall back to per-branch checks on failure to produce a precise error.
    try:
        result = _run_git(
            ["rev-list", "--left-right", "--count", f"{run_branch}...{source_branch}"],
            cwd=repo_path,
        )
    except GitCommandError:
        if not _branch_exists(repo_path, run_branch):
            raise BranchNotFoundError(run_branch)
        raise BranchNotFoundError(source_branch)
    parts = result.stdout.strip().split("\t")
    ahead_count = int(parts[0])
    behind_count = int(parts[1])

    # Check if merge would be clean using merge-tree (git 2.38+)
    can_merge_cleanly = True
    has_conflicts = False
    predicted_conflict_count = 0

    if behind_count > 0:
        # merge-tree --write-tree returns exit 0 for clean, exit 1 for conflict
        # On conflict, it outputs "CONFLICT" lines in stdout
        result = subprocess.run(
            ["git", "merge-tree", "--write-tree", run_branch, source_branch],
            cwd=repo_path,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            # Non-zero exit = conflicts
            can_merge_cleanly = False
            has_conflicts = True
            # Count CONFLICT lines to get predicted conflict file count
            conflict_lines = [
                line for line in result.stdout.splitlines() if line.startswith("CONFLICT")
            ]
            predicted_conflict_count = len(conflict_lines)
        elif "CONFLICT" in result.stdout:
            # Some git versions output CONFLICT in stdout even with exit 0
            can_merge_cleanly = False
            has_conflicts = True
            conflict_lines = [
                line for line in result.stdout.splitlines() if line.startswith("CONFLICT")
            ]
            predicted_conflict_count = len(conflict_lines)

    return BranchStatus(
        behind_count=behind_count,
        ahead_count=ahead_count,
        can_merge_cleanly=can_merge_cleanly,
        has_conflicts=has_conflicts,
        predicted_conflict_count=predicted_conflict_count,
    )


def back_merge(
    repo_path: Path,
    source_branch: str,
    abort_on_conflict: bool = True,
) -> str | BackMergeResult:
    """Merge source branch into the current branch (in worktree).

    This is run inside the worktree directory to pull updates from
    the source branch into the run branch.

    Args:
        repo_path: Path to the worktree directory
        source_branch: The source branch to merge from
        abort_on_conflict: If True (default), abort the merge and raise
            MergeConflictError on conflict (backward-compatible behavior).
            If False, leave the merge in-progress state and return a
            BackMergeResult with status="conflicts" and the conflict file list.

    Returns:
        When abort_on_conflict=True: the merge commit SHA (str).
        When abort_on_conflict=False: a BackMergeResult with status "clean"
            or "conflicts".

    Raises:
        BranchNotFoundError: If source branch doesn't exist
        MergeConflictError: If merge has conflicts and abort_on_conflict=True
    """
    if not _branch_exists(repo_path, source_branch):
        raise BranchNotFoundError(source_branch)

    # Get current branch name for error messages
    current_result = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_path)
    current_branch = current_result.stdout.strip()

    try:
        _run_git_with_identity(["merge", source_branch, "--no-edit"], cwd=repo_path)
    except GitCommandError:
        # Check for conflicts
        conflicting = _get_conflict_files(repo_path)
        if abort_on_conflict:
            # Abort the merge and raise (backward-compatible behavior)
            subprocess.run(
                ["git", "merge", "--abort"],
                cwd=repo_path,
                capture_output=True,
                text=True,
            )
            raise MergeConflictError(source_branch, current_branch, conflicting)
        # Leave merge in-progress; return conflict details
        return BackMergeResult(
            status="conflicts",
            merge_commit_sha=None,
            conflict_files=conflicting,
            conflict_count=len(conflicting),
        )

    # Clean merge — return the merge commit SHA
    sha = _run_git(["rev-parse", "HEAD"], cwd=repo_path).stdout.strip()
    if abort_on_conflict:
        # Original return type for backward compatibility
        return sha
    return BackMergeResult(
        status="clean",
        merge_commit_sha=sha,
        conflict_files=[],
        conflict_count=0,
    )


def revert_back_merge(repo_path: Path, merge_sha: str) -> RevertBackMergeResult:
    """Revert the last back merge commit using git revert.

    Args:
        repo_path: Path to the worktree directory
        merge_sha: SHA of the merge commit to revert

    Returns:
        RevertBackMergeResult with the SHA of the new revert commit and
        the new HEAD SHA.

    Raises:
        GitCommandError: If the git revert operation fails
    """
    # -m 1 selects the first parent (the run branch before the back merge)
    # as the mainline, effectively undoing the merge.
    _run_git_with_identity(["revert", "--no-edit", "-m", "1", merge_sha], cwd=repo_path)
    new_head = _run_git(["rev-parse", "HEAD"], cwd=repo_path).stdout.strip()
    return RevertBackMergeResult(reverted_commit=merge_sha, new_head=new_head)


def sync_branch_to_worktree(repo_path: Path, branch: str, worktree_path: Path) -> None:
    """Update a branch ref to match the worktree HEAD.

    Worktrees may operate with a detached HEAD, causing the named branch
    to fall behind. This syncs the branch to the worktree's actual HEAD
    so that merge operations use the correct commit.
    """
    wt_head = _run_git(["rev-parse", "HEAD"], cwd=worktree_path).stdout.strip()
    branch_sha = _run_git(["rev-parse", branch], cwd=repo_path).stdout.strip()
    if wt_head != branch_sha:
        _run_git_reading_worktrees(["branch", "-f", branch, wt_head], cwd=repo_path)


def merge_child_into_parent(
    parent_worktree_path: Path,
    parent_run_id: str,
    child_run_id: str,
    *,
    child_worktree_path: Path | None = None,
    abort_on_conflict: bool = False,
) -> ParentChildMergeResult:
    """Merge a completed child run branch into its parent run branch.

    The merge happens in the parent run worktree. It never checks out or merges
    into the source branch, and it refuses to run unless the parent run branch
    is already checked out.
    """
    parent_branch = f"orchestrator/run-{parent_run_id}"
    child_branch = f"orchestrator/run-{child_run_id}"
    protected_branches = {"main", "master"}

    if not _branch_exists(parent_worktree_path, parent_branch):
        raise BranchNotFoundError(parent_branch)
    if not _branch_exists(parent_worktree_path, child_branch):
        raise BranchNotFoundError(child_branch)

    if child_worktree_path is not None and child_worktree_path.exists():
        sync_branch_to_worktree(parent_worktree_path, child_branch, child_worktree_path)

    current_branch = _run_git(
        ["rev-parse", "--abbrev-ref", "HEAD"],
        cwd=parent_worktree_path,
    ).stdout.strip()
    if current_branch in protected_branches:
        raise BranchSafetyError(
            f"Refusing to accept child run into protected branch {current_branch}"
        )
    if current_branch != parent_branch:
        raise BranchSafetyError(f"Parent worktree is on {current_branch}, expected {parent_branch}")

    dirty_files = _get_dirty_files(parent_worktree_path)
    if dirty_files:
        raise DirtyWorkingTreeError(current_branch, dirty_files)

    try:
        _run_git_with_identity(
            ["merge", "--no-ff", child_branch, "--no-edit"], cwd=parent_worktree_path
        )
    except GitCommandError:
        conflict_files = _get_conflict_files(parent_worktree_path)
        if abort_on_conflict:
            subprocess.run(
                ["git", "merge", "--abort"],
                cwd=parent_worktree_path,
                capture_output=True,
                text=True,
            )
            raise MergeConflictError(child_branch, parent_branch, conflict_files)
        return ParentChildMergeResult(
            status="conflicts",
            parent_branch=parent_branch,
            child_branch=child_branch,
            merge_commit_sha=None,
            conflict_files=conflict_files,
            conflict_count=len(conflict_files),
        )

    merge_commit_sha = _run_git(["rev-parse", "HEAD"], cwd=parent_worktree_path).stdout.strip()
    return ParentChildMergeResult(
        status="clean",
        parent_branch=parent_branch,
        child_branch=child_branch,
        merge_commit_sha=merge_commit_sha,
        conflict_files=[],
        conflict_count=0,
    )


def _get_dirty_files(repo_path: Path) -> list[str]:
    """Get list of dirty (uncommitted) files in the working tree."""
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        # Each line starts with a 2-char status code + space + filename
        # The code itself may start with a space, so the output must not be stripped.
        return [line[3:] for line in result.stdout.split("\n") if line]
    except subprocess.CalledProcessError:
        return []


def _stash_tracked_changes(repo_path: Path) -> str | None:
    """Stash tracked changes and return the stash commit, or None if there were none.

    ``git stash push`` succeeds without stashing anything when only untracked files are
    dirty, and other worktrees share the stash list, so the newest entry is not
    necessarily ours. A unique message identifies it.
    """
    message = f"merge-back auto-stash {uuid.uuid4().hex}"
    _run_git(["stash", "push", "-m", message], cwd=repo_path)
    entries = _run_git(["stash", "list", "--format=%H %gs"], cwd=repo_path).stdout.splitlines()
    return next((entry.split(" ", 1)[0] for entry in entries if entry.endswith(message)), None)


def _restore_stash(repo_path: Path, stash: str, *, restore_index: bool) -> None:
    """Apply the given stash commit, then drop its entry from the stash list."""
    options = ["--index"] if restore_index else []
    _run_git(["stash", "apply", *options, stash], cwd=repo_path)
    entries = _run_git(["stash", "list", "--format=%H"], cwd=repo_path).stdout.split()
    if stash in entries:
        _run_git(["stash", "drop", f"stash@{{{entries.index(stash)}}}"], cwd=repo_path)


def _commit_all_changes(repo_path: Path, message: str) -> str:
    """Commit everything and return the tree of the previous index.

    If the commit is refused, for example by a hook, the index is put back first.
    """
    index_tree = _run_git(["write-tree"], cwd=repo_path).stdout.strip()
    try:
        _run_git(["add", "-A"], cwd=repo_path)
        _run_git_with_identity(["commit", "-m", message], cwd=repo_path)
    except GitCommandError:
        _run_git(["read-tree", index_tree], cwd=repo_path)
        raise
    return index_tree


def _undo_merge_back(
    repo_path: Path,
    *,
    branch: str,
    commit: str,
    stash: str | None,
    committed_index: str | None,
) -> None:
    """Return the main checkout to where it was before a merge-back that failed.

    Args:
        repo_path: Path to the main git repository
        branch: The branch that was checked out, empty for a detached HEAD
        commit: The commit that was checked out, including the user's changes if they
            were committed
        stash: The stash commit that holds the user's changes, if they were stashed
        committed_index: The index tree from before the user's changes were committed,
            if they were
    """
    # A squash merge has no MERGE_HEAD, so `git merge --abort` would refuse. This also
    # discards staged changes: the user's own must already be stashed or committed.
    _run_git(["reset", "--merge"], cwd=repo_path)
    # Without the option, Git reads every other worktree's entry and dies if one vanishes
    # meanwhile. It would also refuse a branch that another worktree uses as well, although
    # this checkout was already on it.
    target = ["--ignore-other-worktrees", branch] if branch else ["--detach", commit]
    _run_git(["switch", *target], cwd=repo_path)
    if committed_index is not None:
        _run_git(["reset", "--soft", "HEAD~1"], cwd=repo_path)
        _run_git(["read-tree", committed_index], cwd=repo_path)
    if stash is not None:
        _restore_stash(repo_path, stash, restore_index=True)


def merge_back(
    main_repo_path: Path,
    run_branch: str,
    source_branch: str,
    strategy: str = "squash",
    worktree_path: Path | None = None,
    dirty_action: str | None = None,
    check_history: Callable[[str, str], None] | None = None,
) -> str:
    """Merge run branch back into source branch.

    This is run in the main repo directory. If the merge is refused or conflicts, the
    checked-out branch, the index, the files and the stash list are put back as they were.

    Args:
        main_repo_path: Path to the main git repository
        run_branch: The run's branch to merge from
        source_branch: The target branch to merge into
        strategy: "squash" or "merge"
        worktree_path: If provided, sync the branch ref to the worktree HEAD first
        dirty_action: How to handle dirty working tree. None = raise error,
            "stash" = stash tracked changes and leave untracked files in place,
            "commit" = auto-commit WIP.
        check_history: Called with the run branch and the source branch before a "merge",
            which adds the run's commits to the source branch. It raises to refuse them.
            Nothing in the main checkout has changed by then. A "squash" adds no commit of
            the run, so it is not checked.

    Returns:
        The resulting commit SHA

    Raises:
        BranchNotFoundError: If either branch doesn't exist
        MergeConflictError: If merge has conflicts
        DirtyWorkingTreeError: If working tree is dirty and dirty_action is None
    """
    if not _branch_exists(main_repo_path, run_branch):
        raise BranchNotFoundError(run_branch)
    if not _branch_exists(main_repo_path, source_branch):
        raise BranchNotFoundError(source_branch)

    # Sync branch ref to worktree HEAD (worktrees may operate detached)
    if worktree_path and worktree_path.exists():
        sync_branch_to_worktree(main_repo_path, run_branch, worktree_path)
    if check_history is not None and strategy != "squash":
        check_history(run_branch, source_branch)

    branch = _run_git(["branch", "--show-current"], cwd=main_repo_path).stdout.strip()

    # Check for dirty working tree before checkout
    dirty_files = _get_dirty_files(main_repo_path)
    stash: str | None = None
    committed_index: str | None = None
    if dirty_files:
        if dirty_action is None:
            raise DirtyWorkingTreeError(branch or "HEAD", dirty_files)
        elif dirty_action == "stash":
            stash = _stash_tracked_changes(main_repo_path)
        elif dirty_action == "commit":
            committed_index = _commit_all_changes(
                main_repo_path, "WIP: auto-commit before merge-back"
            )
    commit = _run_git(["rev-parse", "HEAD"], cwd=main_repo_path).stdout.strip()

    try:
        _run_git_reading_worktrees(["checkout", source_branch], cwd=main_repo_path)
        try:
            if strategy == "squash":
                _run_git_with_identity(["merge", "--squash", run_branch], cwd=main_repo_path)
                # Squash merge requires an explicit commit
                _run_git_with_identity(
                    ["commit", "-m", f"Squash merge from {run_branch}"],
                    cwd=main_repo_path,
                )
            else:
                _run_git_with_identity(
                    ["merge", "--no-ff", run_branch, "--no-edit"], cwd=main_repo_path
                )
        except GitCommandError as e:
            conflicting = _get_conflict_files(main_repo_path)
            raise MergeConflictError(run_branch, source_branch, conflicting) from e
    except GitError:
        _undo_merge_back(
            main_repo_path,
            branch=branch,
            commit=commit,
            stash=stash,
            committed_index=committed_index,
        )
        raise

    if stash is not None:
        _restore_stash(main_repo_path, stash, restore_index=False)

    # Return the commit SHA
    result = _run_git(["rev-parse", "HEAD"], cwd=main_repo_path)
    return result.stdout.strip()
