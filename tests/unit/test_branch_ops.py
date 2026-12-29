"""Integration tests for branch operations using real git repos."""

import shlex
import shutil
from pathlib import Path
from typing import Any

import pytest

from orchestrator.git import back_merge, get_branch_status, merge_back, merge_child_into_parent
from orchestrator.git.errors import (
    BranchNotFoundError,
    BranchSafetyError,
    DirtyWorkingTreeError,
    GitCommandError,
    GitError,
    MergeConflictError,
)

from tests.unit.git_helpers import _commit_file, _git
from tests.worktree_races import unreadable_worktree, worktree_removed_while_git_reads_it


@pytest.fixture
def git_repo(tmp_path: Path, _unit_base_repo: Path) -> Path:
    """Copy the session-scoped base repo for this test.

    Using shutil.copytree instead of git init + config + commit saves ~100 ms
    per test (5-6 subprocess calls → 0) because copytree transfers .git/config
    verbatim, including user.email / user.name.  The base repo is already on
    main so no branch rename is needed.
    """
    return Path(shutil.copytree(str(_unit_base_repo), str(tmp_path / "repo")))


@pytest.fixture
def repo_with_run_branch(git_repo: Path) -> tuple[Path, str, str]:
    """Create a repo with a run branch diverged from main.

    Returns: (repo_path, run_branch, source_branch)
    """
    run_branch = "orchestrator/run-test"
    source_branch = "main"

    # Create run branch from main
    _git(["checkout", "-b", run_branch], cwd=git_repo)
    _git(["checkout", source_branch], cwd=git_repo)

    return git_repo, run_branch, source_branch


def _checkout_state(repo: Path) -> dict[str, Any]:
    """Everything a person would notice if a merge did not clean up after itself."""
    git_dir = repo / ".git"
    return {
        "branch": _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=repo),
        "commit": _git(["rev-parse", "HEAD"], cwd=repo),
        "branches": _git(["for-each-ref", "refs/heads"], cwd=repo),
        "index": _git(["ls-files", "--stage"], cwd=repo),
        "stashes": _git(["stash", "list", "--format=%H %gs"], cwd=repo),
        "files": {
            str(path.relative_to(repo)): path.read_text()
            for path in sorted(repo.rglob("*"))
            if path.is_file() and git_dir not in path.parents
        },
        "unfinished merge": [
            name for name in ("MERGE_HEAD", "MERGE_MSG", "SQUASH_MSG") if (git_dir / name).exists()
        ],
    }


def _stash_an_unrelated_edit(repo: Path) -> None:
    """Leave the kind of old stash that merge-back must never touch."""
    (repo / "README.md").write_text("old unrelated edit\n")
    _git(["stash", "push", "-m", "someone's older stash"], cwd=repo)


def _edit_without_committing(repo: Path) -> None:
    """One file staged and then edited again, one only staged, one untracked."""
    (repo / "README.md").write_text("staged edit\n")
    (repo / "added.txt").write_text("added\n")
    _git(["add", "README.md", "added.txt"], cwd=repo)
    (repo / "README.md").write_text("staged edit\nand a later one\n")
    (repo / "notes.txt").write_text("mine\n")


class TestGetBranchStatus:
    def test_no_divergence(self, repo_with_run_branch: tuple[Path, str, str]) -> None:
        repo, run_branch, source = repo_with_run_branch

        status = get_branch_status(repo, run_branch, source)

        assert status.behind_count == 0
        assert status.ahead_count == 0
        assert status.can_merge_cleanly is True
        assert status.has_conflicts is False

    def test_ahead_only(self, repo_with_run_branch: tuple[Path, str, str]) -> None:
        repo, run_branch, source = repo_with_run_branch

        # Make a commit on the run branch
        _git(["checkout", run_branch], cwd=repo)
        _commit_file(repo, "feature.py", "# feature", "Add feature")
        _git(["checkout", source], cwd=repo)

        status = get_branch_status(repo, run_branch, source)

        assert status.ahead_count == 1
        assert status.behind_count == 0
        assert status.can_merge_cleanly is True

    def test_behind_only(self, repo_with_run_branch: tuple[Path, str, str]) -> None:
        repo, run_branch, source = repo_with_run_branch

        # Make a commit on source
        _commit_file(repo, "hotfix.py", "# hotfix", "Add hotfix")

        status = get_branch_status(repo, run_branch, source)

        assert status.ahead_count == 0
        assert status.behind_count == 1
        assert status.can_merge_cleanly is True
        assert status.has_conflicts is False

    def test_diverged(self, repo_with_run_branch: tuple[Path, str, str]) -> None:
        repo, run_branch, source = repo_with_run_branch

        # Commit on run branch
        _git(["checkout", run_branch], cwd=repo)
        _commit_file(repo, "feature.py", "# feature", "Add feature")

        # Commit on source (different file = no conflict)
        _git(["checkout", source], cwd=repo)
        _commit_file(repo, "hotfix.py", "# hotfix", "Add hotfix")

        status = get_branch_status(repo, run_branch, source)

        assert status.ahead_count == 1
        assert status.behind_count == 1
        assert status.can_merge_cleanly is True
        assert status.has_conflicts is False

    def test_diverged_with_conflicts(self, repo_with_run_branch: tuple[Path, str, str]) -> None:
        repo, run_branch, source = repo_with_run_branch

        # Commit on run branch modifying README
        _git(["checkout", run_branch], cwd=repo)
        _commit_file(repo, "README.md", "# Run changes\n", "Modify README on run")

        # Commit on source modifying same file
        _git(["checkout", source], cwd=repo)
        _commit_file(repo, "README.md", "# Source changes\n", "Modify README on source")

        status = get_branch_status(repo, run_branch, source)

        assert status.ahead_count == 1
        assert status.behind_count == 1
        assert status.has_conflicts is True
        assert status.can_merge_cleanly is False

    def test_branch_not_found(self, git_repo: Path) -> None:
        with pytest.raises(BranchNotFoundError, match="nonexistent"):
            get_branch_status(git_repo, "nonexistent", "main")

    def test_source_not_found(self, git_repo: Path) -> None:
        with pytest.raises(BranchNotFoundError, match="nonexistent"):
            get_branch_status(git_repo, "main", "nonexistent")


class TestBackMerge:
    def test_clean_merge(self, git_repo: Path) -> None:
        """Back-merge source into run branch when no conflicts."""
        run_branch = "orchestrator/run-test"
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "feature.py", "# feature", "Add feature")

        # Add a commit on main
        _git(["checkout", "main"], cwd=git_repo)
        _commit_file(git_repo, "hotfix.py", "# hotfix", "Add hotfix")

        # Switch to run branch and back-merge
        _git(["checkout", run_branch], cwd=git_repo)
        sha = back_merge(git_repo, "main")

        assert sha
        # Verify the hotfix file exists on run branch now
        assert (git_repo / "hotfix.py").exists()
        assert (git_repo / "feature.py").exists()

    def test_conflict_raises_error(self, git_repo: Path) -> None:
        """Back-merge raises MergeConflictError on conflict."""
        run_branch = "orchestrator/run-test"
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "README.md", "# Run version\n", "Modify on run")

        # Modify same file on main
        _git(["checkout", "main"], cwd=git_repo)
        _commit_file(git_repo, "README.md", "# Main version\n", "Modify on main")

        # Switch to run branch and try back-merge
        _git(["checkout", run_branch], cwd=git_repo)
        with pytest.raises(MergeConflictError) as exc_info:
            back_merge(git_repo, "main")

        assert exc_info.value.source == "main"
        assert exc_info.value.target == run_branch
        assert "README.md" in exc_info.value.conflicting_files

    def test_branch_not_found(self, git_repo: Path) -> None:
        with pytest.raises(BranchNotFoundError, match="nonexistent"):
            back_merge(git_repo, "nonexistent")

    def test_no_op_when_already_up_to_date(self, git_repo: Path) -> None:
        """Back-merge is a no-op when run branch already has all source commits."""
        run_branch = "orchestrator/run-test"
        _git(["checkout", "-b", run_branch], cwd=git_repo)

        sha = back_merge(git_repo, "main")
        # Should succeed with current HEAD (already up to date)
        assert sha == _git(["rev-parse", "HEAD"], cwd=git_repo)


class TestMergeBack:
    def test_squash_strategy(self, git_repo: Path) -> None:
        """Merge-back with squash strategy creates a single commit."""
        run_branch = "orchestrator/run-test"

        # Create run branch with multiple commits
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "file1.py", "# file 1", "Add file 1")
        _commit_file(git_repo, "file2.py", "# file 2", "Add file 2")

        sha = merge_back(git_repo, run_branch, "main", strategy="squash")

        assert sha
        # Should be on main now
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=git_repo) == "main"
        # Files should exist
        assert (git_repo / "file1.py").exists()
        assert (git_repo / "file2.py").exists()
        # Check that it was a squash (main should have initial commit + 1 squash commit)
        log = _git(["log", "--oneline"], cwd=git_repo)
        assert len(log.strip().split("\n")) == 2  # initial + squash

    def test_merge_strategy(self, git_repo: Path) -> None:
        """Merge-back with merge strategy preserves history."""
        run_branch = "orchestrator/run-test"

        # Create run branch with multiple commits
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "file1.py", "# file 1", "Add file 1")
        _commit_file(git_repo, "file2.py", "# file 2", "Add file 2")

        sha = merge_back(git_repo, run_branch, "main", strategy="merge")

        assert sha
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=git_repo) == "main"
        assert (git_repo / "file1.py").exists()
        assert (git_repo / "file2.py").exists()
        # Merge commit preserves all history
        log = _git(["log", "--oneline"], cwd=git_repo)
        # initial + 2 feature commits + 1 merge commit = 4
        assert len(log.strip().split("\n")) == 4

    def test_refused_history_changes_nothing(self, git_repo: Path) -> None:
        """The check sees the commits that would be merged, before anything has moved."""
        run_branch = "orchestrator/run-test"
        worktree = git_repo.parent / "worktree"
        _git(["branch", run_branch], cwd=git_repo)
        _git(["worktree", "add", "--detach", str(worktree), run_branch], cwd=git_repo)
        last = _commit_file(worktree, "file1.py", "# file 1", "Add file 1")
        (git_repo / "README.md").write_text("edited")
        checked: list[tuple[str, str]] = []

        def refuse(new: str, known: str) -> None:
            checked.append((_git(["rev-parse", new], cwd=git_repo), known))
            raise ValueError("refused")

        def merge(strategy: str) -> str:
            return merge_back(
                git_repo,
                run_branch,
                "main",
                strategy=strategy,
                worktree_path=worktree,
                dirty_action="commit",
                check_history=refuse,
            )

        before = _checkout_state(git_repo)
        with pytest.raises(ValueError, match="refused"):
            merge("merge")

        assert checked == [(last, "main")]
        after = _checkout_state(git_repo)
        # Only the run branch has caught up with its worktree.
        assert after.pop("branches") != before.pop("branches")
        assert after == before

        # A squash adds no commit of the run.
        merge("squash")
        assert checked == [(last, "main")]
        assert last not in _git(["rev-list", "main"], cwd=git_repo)

    def test_conflict_raises_error(self, git_repo: Path) -> None:
        """Merge-back raises MergeConflictError on conflict."""
        run_branch = "orchestrator/run-test"

        # Diverge the branches with conflicting changes
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "README.md", "# Run version\n", "Modify on run")

        _git(["checkout", "main"], cwd=git_repo)
        _commit_file(git_repo, "README.md", "# Main version\n", "Modify on main")

        with pytest.raises(MergeConflictError) as exc_info:
            merge_back(git_repo, run_branch, "main", strategy="squash")

        assert exc_info.value.source == run_branch
        assert exc_info.value.target == "main"

    def test_branch_not_found(self, git_repo: Path) -> None:
        with pytest.raises(BranchNotFoundError, match="nonexistent"):
            merge_back(git_repo, "nonexistent", "main")

    def test_uncommitted_work_is_refused_stashed_or_committed_as_asked(
        self, git_repo: Path
    ) -> None:
        """Merge-back never drops work found in the main checkout."""
        run_branch = "orchestrator/run-test"
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "feature.py", "# feature", "Add feature")
        _git(["checkout", "main"], cwd=git_repo)
        before = _git(["rev-parse", "main"], cwd=git_repo)

        (git_repo / "notes.txt").write_text("mine")
        (git_repo / "README.md").write_text("edited\n")
        dirty = _checkout_state(git_repo)
        with pytest.raises(DirtyWorkingTreeError) as refused:
            merge_back(git_repo, run_branch, "main")
        assert refused.value.branch == "main"
        assert refused.value.dirty_files == ["README.md", "notes.txt"]
        assert _checkout_state(git_repo) == dirty

        merged = merge_back(git_repo, run_branch, "main", dirty_action="stash")
        assert (git_repo / "README.md").read_text() == "edited\n"
        assert (git_repo / "notes.txt").read_text() == "mine"
        changed = _git(["diff", "--name-only", before, merged], cwd=git_repo)
        assert changed.splitlines() == ["feature.py"]
        assert _git(["stash", "list"], cwd=git_repo) == ""

        _git(["checkout", run_branch], cwd=git_repo)
        _commit_file(git_repo, "more.py", "# more", "Add more")
        _git(["checkout", "main"], cwd=git_repo)
        merged = merge_back(git_repo, run_branch, "main", strategy="merge", dirty_action="commit")
        assert _git(["status", "--porcelain"], cwd=git_repo) == ""
        assert _git(["show", f"{merged}:README.md"], cwd=git_repo) == "edited"
        assert _git(["show", f"{merged}:notes.txt"], cwd=git_repo) == "mine"
        assert _git(["show", f"{merged}:more.py"], cwd=git_repo) == "# more"

    @pytest.mark.parametrize("has_older_stash", [True, False])
    def test_stashing_only_untracked_files_leaves_other_stashes_alone(
        self, git_repo: Path, has_older_stash: bool
    ) -> None:
        """Git has nothing to stash here, so there is nothing to restore either."""
        run_branch = "orchestrator/run-test"
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "feature.py", "# feature", "Add feature")
        _git(["checkout", "main"], cwd=git_repo)
        if has_older_stash:
            _stash_an_unrelated_edit(git_repo)
        (git_repo / "notes.txt").write_text("mine\n")
        before = _checkout_state(git_repo)

        merged = merge_back(git_repo, run_branch, "main", dirty_action="stash")

        after = _checkout_state(git_repo)
        assert _git(["rev-parse", "main"], cwd=git_repo) == merged
        assert after["stashes"] == before["stashes"]
        assert after["files"] == {**before["files"], "feature.py": "# feature"}
        assert _git(["status", "--porcelain"], cwd=git_repo) == "?? notes.txt"

    @pytest.mark.parametrize(
        ("strategy", "dirty_action", "checked_out"),
        [
            ("squash", None, "main"),
            ("squash", "stash", "main"),
            ("squash", "commit", "topic"),
            ("merge", "stash", "topic"),
            ("merge", "commit", "main"),
            ("squash", "stash", "detached"),
            ("squash", "commit", "detached"),
        ],
    )
    def test_conflict_leaves_the_main_checkout_as_it_was(
        self, git_repo: Path, strategy: str, dirty_action: str | None, checked_out: str
    ) -> None:
        run_branch = "orchestrator/run-test"
        _commit_file(git_repo, "shared.py", "x = 0\n", "Add shared")
        _git(["branch", "topic"], cwd=git_repo)
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "feature.py", "# feature", "Add feature")
        _commit_file(git_repo, "shared.py", "x = 'run'\n", "Run: shared")
        _git(["checkout", "main"], cwd=git_repo)
        _commit_file(git_repo, "shared.py", "x = 'main'\n", "Main: shared")
        _git(["checkout", "main~1" if checked_out == "detached" else checked_out], cwd=git_repo)
        _stash_an_unrelated_edit(git_repo)
        if dirty_action is not None:
            _edit_without_committing(git_repo)
        before = _checkout_state(git_repo)

        with pytest.raises(MergeConflictError) as conflict:
            merge_back(git_repo, run_branch, "main", strategy=strategy, dirty_action=dirty_action)

        assert conflict.value.conflicting_files == ["shared.py"]
        assert _checkout_state(git_repo) == before

    @pytest.mark.parametrize("dirty_action", ["stash", "commit"])
    def test_a_commit_refused_by_a_hook_leaves_the_main_checkout_as_it_was(
        self, git_repo: Path, dirty_action: str
    ) -> None:
        run_branch = "orchestrator/run-test"
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "feature.py", "# feature", "Add feature")
        _git(["checkout", "main"], cwd=git_repo)
        _stash_an_unrelated_edit(git_repo)
        _edit_without_committing(git_repo)
        hook = git_repo / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        before = _checkout_state(git_repo)

        with pytest.raises(GitError):
            merge_back(git_repo, run_branch, "main", dirty_action=dirty_action)

        assert _checkout_state(git_repo) == before

    def test_an_untracked_file_in_the_way_is_kept_and_the_merge_refused(
        self, git_repo: Path
    ) -> None:
        """Whether Git meets the file while merging or already while changing branch."""
        run_branch = "orchestrator/run-test"
        _git(["branch", "topic"], cwd=git_repo)
        _git(["checkout", "-b", run_branch], cwd=git_repo)
        _commit_file(git_repo, "feature.py", "# feature", "Add feature")
        _git(["checkout", "main"], cwd=git_repo)
        _stash_an_unrelated_edit(git_repo)
        (git_repo / "feature.py").write_text("mine\n")
        before = _checkout_state(git_repo)
        with pytest.raises(GitError):
            merge_back(git_repo, run_branch, "main", dirty_action="stash")
        assert _checkout_state(git_repo) == before

        (git_repo / "feature.py").unlink()
        _commit_file(git_repo, "hotfix.py", "# hotfix", "Add hotfix")
        _git(["checkout", "topic"], cwd=git_repo)
        _edit_without_committing(git_repo)
        (git_repo / "hotfix.py").write_text("mine\n")
        before = _checkout_state(git_repo)
        with pytest.raises(GitError):
            merge_back(git_repo, run_branch, "main", dirty_action="stash")
        assert _checkout_state(git_repo) == before


class TestMergeBackWhileOtherWorktreesChange:
    """Other runs, gates and checks add and remove worktrees of the same repository."""

    RUN_BRANCH = "orchestrator/run-test"

    @pytest.fixture
    def repo(self, git_repo: Path) -> Path:
        """``topic`` is checked out, and ``main`` and the run branch have new commits."""
        git_repo = git_repo.resolve()
        _commit_file(git_repo, "shared.py", "x = 0\n", "Add shared")
        _git(["branch", "topic"], cwd=git_repo)
        _git(["checkout", "-b", self.RUN_BRANCH], cwd=git_repo)
        _commit_file(git_repo, "feature.py", "# feature\n", "Add feature")
        _git(["checkout", "main"], cwd=git_repo)
        _commit_file(git_repo, "hotfix.py", "# hotfix\n", "Add hotfix")
        _git(["checkout", "topic"], cwd=git_repo)
        return git_repo

    def _add_conflict(self, repo: Path) -> None:
        for branch, content in ((self.RUN_BRANCH, "x = 'run'\n"), ("main", "x = 'main'\n")):
            _git(["checkout", branch], cwd=repo)
            _commit_file(repo, "shared.py", content, "Change shared")
        _git(["checkout", "topic"], cwd=repo)

    @pytest.mark.parametrize(
        ("strategy", "checked_out"), [("squash", "topic"), ("merge", "detached")]
    )
    def test_source_branch_is_checked_out_while_another_worktree_vanishes(
        self, repo: Path, tmp_path: Path, strategy: str, checked_out: str
    ) -> None:
        if checked_out == "detached":
            _git(["checkout", "--detach"], cwd=repo)
        _edit_without_committing(repo)

        with worktree_removed_while_git_reads_it(
            repo, tmp_path / "other", when=lambda: True
        ) as removed:
            merged = merge_back(
                repo, self.RUN_BRANCH, "main", strategy=strategy, dirty_action="stash"
            )

        assert removed.is_set()
        assert _git(["symbolic-ref", "--short", "HEAD"], cwd=repo) == "main"
        assert _git(["rev-parse", "main"], cwd=repo) == merged
        assert (repo / "feature.py").read_text() == "# feature\n"
        assert (repo / "README.md").read_text() == "staged edit\nand a later one\n"
        assert _git(["stash", "list"], cwd=repo) == ""

    def test_run_branch_is_moved_to_its_worktree_while_another_vanishes(
        self, repo: Path, tmp_path: Path
    ) -> None:
        run = tmp_path / "run"
        _git(["worktree", "add", "--detach", str(run), self.RUN_BRANCH], cwd=repo)
        work = _commit_file(run, "late.py", "# late\n", "Work on a detached HEAD")
        behind = _git(["rev-parse", self.RUN_BRANCH], cwd=repo)

        def moving() -> bool:
            return _git(["rev-parse", self.RUN_BRANCH], cwd=repo) == behind

        with worktree_removed_while_git_reads_it(repo, tmp_path / "other", when=moving) as removed:
            merge_back(repo, self.RUN_BRANCH, "main", worktree_path=run)

        assert removed.is_set()
        assert _git(["rev-parse", self.RUN_BRANCH], cwd=repo) == work
        assert (repo / "late.py").read_text() == "# late\n"

    @pytest.mark.parametrize("dirty_action", ["stash", "commit"])
    def test_undo_returns_to_the_branch_while_another_worktree_vanishes(
        self, repo: Path, tmp_path: Path, dirty_action: str
    ) -> None:
        self._add_conflict(repo)
        _edit_without_committing(repo)
        before = _checkout_state(repo)

        def undoing() -> bool:
            return (repo / ".git" / "HEAD").read_text() == "ref: refs/heads/main\n"

        with (
            worktree_removed_while_git_reads_it(repo, tmp_path / "other", when=undoing),
            pytest.raises(MergeConflictError) as conflict,
        ):
            merge_back(repo, self.RUN_BRANCH, "main", dirty_action=dirty_action)

        assert conflict.value.conflicting_files == ["shared.py"]
        assert _checkout_state(repo) == before

    def test_undo_returns_to_a_branch_that_another_worktree_also_uses(
        self, repo: Path, tmp_path: Path
    ) -> None:
        self._add_conflict(repo)
        _git(["worktree", "add", "--force", str(tmp_path / "other"), "topic"], cwd=repo)
        _edit_without_committing(repo)
        before = _checkout_state(repo)

        with pytest.raises(MergeConflictError):
            merge_back(repo, self.RUN_BRANCH, "main", dirty_action="stash")

        assert _checkout_state(repo) == before

    def test_a_lasting_failure_is_reported_and_leaves_the_main_checkout_as_it_was(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _edit_without_committing(repo)
        before = _checkout_state(repo)

        with (
            unreadable_worktree(repo, tmp_path / "other"),
            pytest.raises(GitCommandError, match="(?s)git checkout main.*other/commondir"),
        ):
            merge_back(repo, self.RUN_BRANCH, "main", dirty_action="stash")

        assert _checkout_state(repo) == before

    def test_a_source_branch_that_another_worktree_uses_is_refused(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _git(["worktree", "add", str(tmp_path / "other"), "main"], cwd=repo)
        before = _checkout_state(repo)

        with pytest.raises(GitCommandError, match="'main' is already (used|checked out)"):
            merge_back(repo, self.RUN_BRANCH, "main")

        assert _checkout_state(repo) == before

    def test_a_checkout_that_failed_after_it_began_is_not_repeated(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """Git exits with the same code when a filter fails halfway."""
        runs = tmp_path / "filter-runs"
        _git(["checkout", "main"], cwd=repo)
        _commit_file(repo, ".gitattributes", "hotfix.py filter=refuse\n", "Add a filter")
        _git(["checkout", "topic"], cwd=repo)
        _git(["config", "filter.refuse.required", "true"], cwd=repo)
        smudge = f"echo run >> {shlex.quote(str(runs))}; false"
        _git(["config", "filter.refuse.smudge", smudge], cwd=repo)

        with pytest.raises(GitCommandError, match="smudge filter refuse failed"):
            merge_back(repo, self.RUN_BRANCH, "main")

        assert runs.read_text() == "run\n"
        assert _git(["branch", "--show-current"], cwd=repo) == "topic"

    @pytest.mark.parametrize(
        ("strategy", "dirty_action"), [("squash", "stash"), ("merge", "commit")]
    )
    @pytest.mark.parametrize("conflict", [False, True])
    def test_no_other_step_reads_another_worktree(
        self, repo: Path, tmp_path: Path, strategy: str, dirty_action: str, conflict: bool
    ) -> None:
        """Only a merge-back that has to change branches meets the entries at all."""
        if conflict:
            self._add_conflict(repo)
        _git(["checkout", "main"], cwd=repo)
        _edit_without_committing(repo)
        before = _checkout_state(repo)

        with unreadable_worktree(repo, tmp_path / "other"):
            if conflict:
                with pytest.raises(MergeConflictError):
                    merge_back(
                        repo, self.RUN_BRANCH, "main", strategy=strategy, dirty_action=dirty_action
                    )
                assert _checkout_state(repo) == before
            else:
                merged = merge_back(
                    repo, self.RUN_BRANCH, "main", strategy=strategy, dirty_action=dirty_action
                )
                assert _git(["rev-parse", "main"], cwd=repo) == merged
                assert (repo / "feature.py").read_text() == "# feature\n"
                assert (repo / "README.md").read_text() == "staged edit\nand a later one\n"


class TestMergeChildIntoParent:
    def test_clean_merge_into_parent_run_branch(self, git_repo: Path) -> None:
        parent_branch = "orchestrator/run-parent"
        child_branch = "orchestrator/run-child"

        _git(["checkout", "-b", parent_branch], cwd=git_repo)
        _git(["checkout", "main"], cwd=git_repo)
        _git(["checkout", "-b", child_branch], cwd=git_repo)
        _commit_file(git_repo, "child.txt", "child work\n", "Child work")

        _git(["checkout", parent_branch], cwd=git_repo)

        result = merge_child_into_parent(git_repo, "parent", "child")

        assert result.status == "clean"
        assert result.parent_branch == parent_branch
        assert result.child_branch == child_branch
        assert result.merge_commit_sha
        assert (git_repo / "child.txt").read_text() == "child work\n"
        assert _git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=git_repo) == parent_branch

    def test_refuses_protected_branch(self, git_repo: Path) -> None:
        parent_branch = "orchestrator/run-parent"
        child_branch = "orchestrator/run-child"
        _git(["branch", parent_branch], cwd=git_repo)
        _git(["branch", child_branch], cwd=git_repo)

        with pytest.raises(BranchSafetyError, match="protected branch main"):
            merge_child_into_parent(git_repo, "parent", "child")

    def test_conflict_result_when_not_aborting(self, git_repo: Path) -> None:
        parent_branch = "orchestrator/run-parent"
        child_branch = "orchestrator/run-child"

        _git(["checkout", "-b", parent_branch], cwd=git_repo)
        _commit_file(git_repo, "README.md", "# Parent\n", "Parent change")

        _git(["checkout", "main"], cwd=git_repo)
        _git(["checkout", "-b", child_branch], cwd=git_repo)
        _commit_file(git_repo, "README.md", "# Child\n", "Child change")

        _git(["checkout", parent_branch], cwd=git_repo)

        result = merge_child_into_parent(git_repo, "parent", "child")

        assert result.status == "conflicts"
        assert result.merge_commit_sha is None
        assert result.conflict_files == ["README.md"]
        assert result.conflict_count == 1
