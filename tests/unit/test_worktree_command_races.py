"""Checks and run worktrees survive other worktrees that appear or vanish.

The gate's own tests for the same race are in ``test_graph_submission_gate.py``, and those
of merge-back in ``test_branch_ops.py``.
"""

from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.git import (
    GitCommandError,
    WorktreeManager,
    checkout_never_began,
    run_branch_command,
    run_worktree_command,
    snapshot,
)
from orchestrator.graph_runtime import execute_check_workspace
from orchestrator.graph_runtime.check_execution import (
    CheckWorkspaceCleanupError,
    CheckWorkspaceExecutionRequest,
    CheckWorkspaceExecutionResult,
    CheckWorkspacePreparationError,
)
from tests.git_repositories import GIT_BIN, GIT_ENV, commit_file, git, init_repo
from tests.worktree_races import (
    registered_worktrees,
    unreadable_worktree,
    worktree_removed_while_git_reads_it,
)

RUN_BRANCH = "orchestrator/run-one"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = (tmp_path / "repo").resolve()
    path.mkdir()
    init_repo(path)
    return path


@pytest.fixture
def manager(repo: Path, tmp_path: Path) -> WorktreeManager:
    return WorktreeManager(repo, (tmp_path / "worktrees").resolve())


@pytest.mark.parametrize(
    ("exit_codes", "may_repeat", "attempts", "waits"),
    [
        ([0], True, 1, []),
        ([128, 0], True, 2, [0.05]),
        ([128, 128, 128, 128, 0], True, 5, [0.05, 0.1, 0.2, 0.4]),
        ([128, 128, 128, 128, 128, 0], True, 5, [0.05, 0.1, 0.2, 0.4]),
        ([128, 0], False, 1, []),
        ([255, 0], True, 1, []),
        ([-9, 0], True, 1, []),
        ([128, 255, 0], True, 2, [0.05]),
    ],
)
def test_worktree_command_is_repeated_only_after_git_died(
    exit_codes: list[int], may_repeat: bool, attempts: int, waits: list[float]
) -> None:
    results = [subprocess.CompletedProcess(["git"], code, "", "") for code in exit_codes]
    pending = iter(results)
    waited: list[float] = []

    result = run_worktree_command(
        lambda: next(pending), may_repeat=lambda: may_repeat, wait=waited.append
    )

    assert result is results[attempts - 1]
    assert waited == waits


def _run_branch_command(
    repo: Path, *args: str
) -> tuple[subprocess.CompletedProcess[str], list[float]]:
    waited: list[float] = []
    result = run_branch_command(
        lambda: subprocess.run(
            [GIT_BIN, "-C", str(repo), *args], capture_output=True, text=True, env=GIT_ENV
        ),
        wait=waited.append,
    )
    return result, waited


@pytest.mark.parametrize("command", [("checkout", "topic"), ("branch", "-f", "topic", "HEAD~1")])
@pytest.mark.parametrize("last_entry", [True, False])
def test_branch_command_is_repeated_after_another_worktree_vanished(
    repo: Path, tmp_path: Path, command: tuple[str, ...], last_entry: bool
) -> None:
    git(["branch", "topic"], cwd=repo)
    commit_file(repo, "work.txt", "done\n", "Work")
    if not last_entry:
        git(["worktree", "add", "--detach", str(tmp_path / "remaining")], cwd=repo)

    with worktree_removed_while_git_reads_it(
        repo, tmp_path / "other", when=lambda: True
    ) as removed:
        result, waited = _run_branch_command(repo, *command)

    assert removed.is_set()
    assert (result.returncode, waited) == (0, [0.05])


@pytest.mark.parametrize("command", [("checkout", "topic"), ("branch", "-f", "topic", "HEAD")])
def test_branch_command_gives_up_on_an_entry_that_stays_unreadable(
    repo: Path, tmp_path: Path, command: tuple[str, ...]
) -> None:
    git(["branch", "topic"], cwd=repo)

    with unreadable_worktree(repo, tmp_path / "other"):
        result, waited = _run_branch_command(repo, *command)

    assert (result.returncode, waited) == (128, [0.05, 0.1, 0.2, 0.4])
    assert "other/commondir" in result.stderr


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        (("checkout", "used"), "already (used|checked out)"),
        (("branch", "-f", "used", "HEAD"), "(used by worktree|checked out)"),
        (("checkout", "locked"), "index.lock.*File exists"),
        (("checkout", "missing"), "did not match"),
    ],
)
def test_branch_command_reports_a_refusal_without_waiting(
    repo: Path, tmp_path: Path, command: tuple[str, ...], reason: str
) -> None:
    """The refusals name a worktree in a directory called ``worktrees`` too, as those of runs do."""
    git(["branch", "locked"], cwd=repo)
    git(["worktree", "add", "-b", "used", str(tmp_path / "worktrees" / "r1")], cwd=repo)
    if command[1] == "locked":
        (repo / ".git" / "index.lock").touch()

    result, waited = _run_branch_command(repo, *command)

    assert result.returncode != 0
    assert re.search(reason, result.stderr)
    assert waited == []


def test_only_an_empty_directory_proves_that_a_checkout_never_began(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    assert not checkout_never_began(checkout)
    checkout.mkdir()
    assert checkout_never_began(checkout)
    (checkout / ".git").touch()
    assert not checkout_never_began(checkout)


async def _run_check(repo: Path, artifacts: Path, command: str) -> CheckWorkspaceExecutionResult:
    captured = snapshot(repo, "accepted")
    return await execute_check_workspace(
        CheckWorkspaceExecutionRequest(
            source_worktree_path=str(repo),
            invocation=command,
            command_text=command,
            shell=True,
            timeout_seconds=10,
            snapshot_id=captured.id,
            snapshot_ref=captured.ref,
            expected_commit_sha=captured.commit_sha,
        ),
        FilesystemArtifactStore(artifacts),
    )


def _forget_checkout(repo: Path, checkout: Path) -> None:
    shutil.rmtree(checkout, ignore_errors=True)
    git(["worktree", "prune", "--expire", "now"], cwd=repo)


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["creation", "removal", "verification"])
async def test_check_survives_another_worktree_vanishing(
    repo: Path, tmp_path: Path, step: str
) -> None:
    ran = tmp_path / "checkout-path"

    def reached() -> bool:
        if step == "creation":
            return True
        return ran.exists() and Path(ran.read_text().strip()).exists() is (step == "removal")

    with worktree_removed_while_git_reads_it(repo, tmp_path / "other", when=reached) as removed:
        result = await _run_check(
            repo, tmp_path / "artifacts", f"pwd -P > {shlex.quote(str(ran))}; cat README.md"
        )

    assert removed.is_set()
    assert (result.status, result.stdout_output) == ("passed", "# Test\n")
    assert not Path(ran.read_text().strip()).exists()
    assert registered_worktrees(repo) == {repo}


@pytest.mark.asyncio
async def test_check_creation_is_not_repeated_once_a_checkout_began(
    repo: Path, tmp_path: Path
) -> None:
    """A checkout can start repository filters, so its failure must stay unconfirmed."""
    runs = tmp_path / "filter-runs"
    commit_file(repo, ".gitattributes", "README.md filter=refuse\n", "Add a filter")
    git(["config", "filter.refuse.required", "true"], cwd=repo)
    git(["config", "filter.refuse.clean", "cat"], cwd=repo)
    git(["config", "filter.refuse.smudge", f"echo run >> {shlex.quote(str(runs))}; false"], repo)

    with pytest.raises(CheckWorkspacePreparationError, match="retained"):
        await _run_check(repo, tmp_path / "artifacts", "true")

    assert runs.read_text(encoding="utf-8") == "run\n"


@pytest.mark.asyncio
async def test_check_creation_refuses_a_lasting_failure(repo: Path, tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    with (
        unreadable_worktree(repo, tmp_path / "other"),
        pytest.raises(CheckWorkspacePreparationError, match="(?s)retained .*fatal: ") as failure,
    ):
        await _run_check(repo, tmp_path / "artifacts", f"touch {shlex.quote(str(ran))}")

    assert not ran.exists()
    retained = Path(str(failure.value).split("retained ", 1)[1].split(":", 1)[0])
    assert list(retained.iterdir()) == []
    retained.rmdir()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("obstacle", "message"),
    [
        ("git worktree lock .", "cannot remove a locked working tree"),
        # Git deletes the entry although files remain, so a second attempt could
        # only say that this is no working tree.
        ("mkdir kept && touch kept/file && chmod 500 kept", "failed to delete .*denied"),
        (": > {other}/commondir", "fatal: "),
    ],
)
async def test_check_cleanup_refuses_a_lasting_obstacle(
    repo: Path, tmp_path: Path, obstacle: str, message: str
) -> None:
    git(["worktree", "add", "--detach", str(tmp_path / "other")], cwd=repo)
    entry = repo / ".git" / "worktrees" / "other"
    answer = (entry / "commondir").read_bytes()
    ran = tmp_path / "checkout-path"
    command = obstacle.format(other=shlex.quote(str(entry)))

    with pytest.raises(CheckWorkspaceCleanupError, match=message) as failure:
        await _run_check(
            repo, tmp_path / "artifacts", f"pwd -P > {shlex.quote(str(ran))}; {command}"
        )

    checkout = Path(ran.read_text().strip())
    assert checkout.is_dir()
    assert str(checkout) in str(failure.value)
    (entry / "commondir").write_bytes(answer)
    if (checkout / "kept").exists():
        (checkout / "kept").chmod(0o700)
    else:
        assert checkout in registered_worktrees(repo)
        git(["worktree", "remove", "--force", "--force", str(checkout)], cwd=repo)
    _forget_checkout(repo, checkout)


def _create(manager: WorktreeManager) -> None:
    manager.create("one")


def _ensure_exists(manager: WorktreeManager) -> None:
    manager.ensure_exists("one")


@pytest.mark.parametrize("add", [_create, _ensure_exists])
@pytest.mark.parametrize("step", ["listing", "creation"])
def test_run_worktree_is_created_while_another_vanishes(
    repo: Path,
    tmp_path: Path,
    manager: WorktreeManager,
    add: Callable[[WorktreeManager], None],
    step: str,
) -> None:
    # The path is reserved after the listing and before Git may create the checkout.
    path = (tmp_path / "worktrees" / "r1").resolve()
    with worktree_removed_while_git_reads_it(
        repo, tmp_path / "other", when=lambda: path.exists() is (step == "creation")
    ) as removed:
        add(manager)

    assert removed.is_set()
    assert [(wt.path, wt.branch) for wt in manager.list()] == [(path, RUN_BRANCH)]
    assert git(["symbolic-ref", "--short", "HEAD"], cwd=path) == RUN_BRANCH
    assert git(["rev-parse", "HEAD"], cwd=path) == git(["rev-parse", "main"], cwd=repo)
    assert (path / "README.md").read_text() == "# Test\n"


def test_run_worktree_is_recreated_on_its_branch_while_another_vanishes(
    repo: Path, tmp_path: Path, manager: WorktreeManager
) -> None:
    first = manager.create("one")
    work = commit_file(first.path, "work.txt", "done\n", "Work of the run")
    shutil.rmtree(first.path)
    path = (tmp_path / "worktrees" / "r1").resolve()

    with worktree_removed_while_git_reads_it(repo, tmp_path / "other", when=path.exists) as removed:
        restored = manager.ensure_exists("one")

    assert removed.is_set()
    assert (restored.path, restored.branch, restored.commit) == (path, RUN_BRANCH, work)
    assert (path / "work.txt").read_text() == "done\n"


def test_interrupted_run_worktree_is_moved_aside_while_another_vanishes(
    repo: Path, tmp_path: Path, manager: WorktreeManager
) -> None:
    interrupted = manager.ensure_exists("one", defer_completion=True)

    def moving() -> bool:
        # The quarantine is recorded just before the move.
        records = (repo / ".git" / "orchestrator-locks").glob("pending-*")
        return interrupted.path.exists() and any('"quarantine"' in p.read_text() for p in records)

    with worktree_removed_while_git_reads_it(repo, tmp_path / "other", when=moving) as removed:
        recreated = manager.ensure_exists("one")

    assert removed.is_set()
    assert recreated.created
    quarantined = list((tmp_path / "worktrees" / ".orchestrator-quarantine").iterdir())
    assert [(path / "README.md").exists() for path in quarantined] == [True]
    assert registered_worktrees(repo) == {repo, recreated.path, *(p.resolve() for p in quarantined)}


def test_run_worktree_creation_is_not_repeated_once_a_checkout_began(
    repo: Path, tmp_path: Path, manager: WorktreeManager
) -> None:
    runs = tmp_path / "filter-runs"
    commit_file(repo, ".gitattributes", "README.md filter=refuse\n", "Add a filter")
    git(["config", "filter.refuse.required", "true"], cwd=repo)
    git(["config", "filter.refuse.smudge", f"echo run >> {shlex.quote(str(runs))}; false"], repo)

    with pytest.raises(GitCommandError, match="git worktree add"):
        manager.ensure_exists("one")

    assert runs.read_text(encoding="utf-8") == "run\n"
    assert registered_worktrees(repo) == {repo}


def test_run_worktree_creation_refuses_a_lasting_failure(
    repo: Path, tmp_path: Path, manager: WorktreeManager
) -> None:
    git(["branch", RUN_BRANCH], cwd=repo)
    with pytest.raises(GitCommandError, match="already exists"):
        manager.create("one")
    assert list((tmp_path / "worktrees").glob("r*")) == []

    elsewhere = tmp_path / "elsewhere"
    git(["worktree", "add", str(elsewhere), RUN_BRANCH], cwd=repo)
    (elsewhere / ".git").rename(elsewhere / "moved")
    git(["worktree", "lock", str(elsewhere)], cwd=repo)
    with pytest.raises(GitCommandError, match="(?s)git worktree add.*already used"):
        manager.ensure_exists("one")
    assert list((tmp_path / "worktrees").glob("r*")) == []


def test_run_worktree_is_listed_and_deleted_while_another_vanishes(
    repo: Path, tmp_path: Path, manager: WorktreeManager
) -> None:
    created = manager.create("one")

    with worktree_removed_while_git_reads_it(
        repo, tmp_path / "other", when=lambda: True
    ) as removed:
        assert [wt.path for wt in manager.list()] == [created.path]
    assert removed.is_set()

    with worktree_removed_while_git_reads_it(
        repo, tmp_path / "other-2", when=lambda: True
    ) as removed:
        manager.delete_path(created.path, force=True)
    assert removed.is_set()
    assert not created.path.exists()
    assert registered_worktrees(repo) == {repo}


def test_run_worktree_listing_and_deletion_refuse_a_lasting_failure(
    repo: Path, tmp_path: Path, manager: WorktreeManager
) -> None:
    created = manager.create("one")

    with unreadable_worktree(repo, tmp_path / "other"):
        with pytest.raises(GitCommandError, match="git worktree list"):
            manager.list()
        with pytest.raises(GitCommandError, match="git worktree remove"):
            manager.delete_path(created.path, force=True)

    assert (created.path / "README.md").exists()
    assert created.path in registered_worktrees(repo)
