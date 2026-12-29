"""Commits by the orchestrator where Git has, and has not, been told who the user is."""

import asyncio
import shutil
from collections.abc import Callable
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from orchestrator.git import (
    GitCommandError,
    apply_prune,
    back_merge,
    commit_uncommitted_changes_or_raise,
    merge_back,
    merge_child_into_parent,
    prepare_snapshot,
    prune_hunks,
    prune_lines,
    revert_back_merge,
    revert_file,
    snapshot,
)
from orchestrator.git.identity import missing_git_identity
from orchestrator.git.snapshot import _run_git as run_snapshot_git
from tests.git_repositories import GIT_ENV
from tests.unit.git_helpers import _commit_file, _git

DEFAULT = "Orchestrator Agent <orchestrator@local>"
ADA = "Ada <ada@example.com>"
RUN_BRANCH = "orchestrator/run-parent"
CHILD_BRANCH = "orchestrator/run-child"


def _people(repo: Path, commit: str) -> tuple[str, str]:
    """The author and the committer of a commit."""
    author, committer = _git(
        ["show", "-s", "--format=%an <%ae>%n%cn <%ce>", commit], cwd=repo
    ).splitlines()
    return author, committer


@pytest.fixture(scope="module")
def _diverged_repo(tmp_path_factory: pytest.TempPathFactory, _unit_base_repo: Path) -> Path:
    """A run branch, its child's branch and main, each with a commit of its own.

    Like a new clone, the repository does not say who the user is.
    """
    repo = tmp_path_factory.mktemp("identity") / "repo"
    shutil.copytree(_unit_base_repo, repo)
    _commit_file(repo, "feature.py", "one = 1\n", "Start feature")
    for branch, name, content in (
        (CHILD_BRANCH, "child.py", "child = 1\n"),
        (RUN_BRANCH, "feature.py", "one = 1\ntwo = 2\n"),
        ("main", "hotfix.py", "fix = 1\n"),
    ):
        if branch != "main":
            _git(["branch", branch, "main"], cwd=repo)
        _git(["checkout", "--quiet", branch], cwd=repo)
        _commit_file(repo, name, content, f"Add {name}")
        _git(["checkout", "--quiet", "main"], cwd=repo)
    _git(["checkout", "--quiet", RUN_BRANCH], cwd=repo)
    _git(["config", "--remove-section", "user"], cwd=repo)
    return repo


def _copy(repo: Path, target: Path) -> Path:
    shutil.copytree(repo, target)
    # `git apply` compares the file times that Git recorded before the copy.
    _git(["update-index", "--refresh"], cwd=target)
    return target


@pytest.fixture
def repo(tmp_path: Path, _diverged_repo: Path) -> Path:
    return _copy(_diverged_repo, tmp_path / "repo")


@pytest.fixture
def repo_of_ada(tmp_path: Path, _diverged_repo: Path) -> Path:
    repo = _copy(_diverged_repo, tmp_path / "ada")
    with (repo / ".git" / "config").open("a") as config:
        config.write("[user]\n\tname = Ada\n\temail = ada@example.com\n")
    return repo


def _prepared_snapshot(repo: Path) -> str:
    return prepare_snapshot(repo, "capture", snapshot_id="capture").commit_sha


def _published_snapshot(repo: Path) -> str:
    return snapshot(repo, "capture").commit_sha


def _finalization(repo: Path) -> str:
    (repo / "feature.py").write_text("finished = 1\n")
    result = commit_uncommitted_changes_or_raise(repo, "Finalize")
    assert result.commit_sha is not None
    return result.commit_sha


def _back_merge(repo: Path) -> str:
    sha = back_merge(repo, "main")
    assert isinstance(sha, str)
    return sha


def _reverted_back_merge(repo: Path) -> str:
    return revert_back_merge(repo, _back_merge(repo)).new_head


def _accepted_child(repo: Path) -> str:
    merged = merge_child_into_parent(repo, "parent", "child")
    assert merged.merge_commit_sha is not None
    return merged.merge_commit_sha


def _squash_merge_back(repo: Path) -> str:
    return merge_back(repo, RUN_BRANCH, "main", strategy="squash")


def _full_merge_back(repo: Path) -> str:
    return merge_back(repo, RUN_BRANCH, "main", strategy="merge")


def _merge_back_after_stash(repo: Path) -> str:
    (repo / "README.md").write_text("# Edited\n")
    sha = merge_back(repo, RUN_BRANCH, "main", dirty_action="stash")
    assert (repo / "README.md").read_text() == "# Edited\n"
    return sha


def _commit_before_merge_back(repo: Path) -> str:
    _git(["checkout", "--quiet", "main"], cwd=repo)
    (repo / "README.md").write_text("# Edited\n")
    merged = merge_back(repo, RUN_BRANCH, "main", dirty_action="commit")
    return f"{merged}~1"


def _pruned_file(repo: Path) -> str:
    return asyncio.run(apply_prune(repo, ["feature.py"], "main~1", "Prune"))[0]


def _pruned_hunk(repo: Path) -> str:
    return asyncio.run(prune_hunks(repo, "feature.py", "main~1", [0], "Prune"))[0]


def _pruned_line(repo: Path) -> str:
    return asyncio.run(prune_lines(repo, "feature.py", "main~1", [(2, 2)], "Prune"))[0]


def _reverted_file(repo: Path) -> str:
    return asyncio.run(revert_file(repo, "feature.py", "main~1"))


COMMITS: list[Callable[[Path], str]] = [
    _prepared_snapshot,
    _published_snapshot,
    _finalization,
    _back_merge,
    _reverted_back_merge,
    _accepted_child,
    _squash_merge_back,
    _full_merge_back,
    _merge_back_after_stash,
    _commit_before_merge_back,
    _pruned_file,
    _pruned_hunk,
    _pruned_line,
    _reverted_file,
]


@pytest.mark.parametrize("commit", COMMITS, ids=lambda commit: commit.__name__.strip("_"))
def test_commits_have_the_users_identity_or_else_the_default_one(
    repo: Path, repo_of_ada: Path, commit: Callable[[Path], str]
) -> None:
    assert _people(repo, commit(repo)) == (DEFAULT, DEFAULT)
    assert _people(repo_of_ada, commit(repo_of_ada)) == (ADA, ADA)


@pytest.mark.parametrize(
    ("known", "missing_roles"),
    [
        ({}, {"AUTHOR", "COMMITTER"}),
        # Half an identity is none: Git refuses it too.
        ({"GIT_AUTHOR_NAME": "Ada"}, {"AUTHOR", "COMMITTER"}),
        ({"GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@example.com"}, {"COMMITTER"}),
        ({"GIT_COMMITTER_NAME": "Ada", "GIT_COMMITTER_EMAIL": "ada@example.com"}, {"AUTHOR"}),
        (
            {
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "user.name",
                "GIT_CONFIG_VALUE_0": "Ada",
                "GIT_CONFIG_KEY_1": "user.email",
                "GIT_CONFIG_VALUE_1": "ada@example.com",
            },
            set[str](),
        ),
    ],
)
def test_only_a_role_that_git_knows_nobody_for_gets_the_default(
    repo: Path, known: dict[str, str], missing_roles: set[str]
) -> None:
    expected = {
        f"GIT_{role}_{field}": value
        for role in missing_roles
        for field, value in (("NAME", "Orchestrator Agent"), ("EMAIL", "orchestrator@local"))
    }

    assert missing_git_identity(repo, {**GIT_ENV, **known}) == expected


def test_a_snapshot_refused_for_another_reason_reports_it(repo: Path, repo_of_ada: Path) -> None:
    attempts: list[Path] = []

    def full_disk(cwd: Path, args: list[str], env: dict[str, str]) -> CompletedProcess[str]:
        if args[0] == "commit-tree":
            attempts.append(cwd)
            raise GitCommandError("git commit-tree", 128, "No space left on device")
        return run_snapshot_git(cwd, args, env)

    for path in (repo, repo_of_ada):
        with pytest.raises(GitCommandError, match="No space left on device"):
            snapshot(path, "capture", run_git=full_disk)

    # Only a missing identity is worth a second attempt.
    assert attempts == [repo, repo, repo_of_ada]
