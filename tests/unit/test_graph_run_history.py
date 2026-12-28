"""Secrets are found in the commits a merge would add, and not only in the final files.

A squash leaves a run's commits behind. A merge brings all of them, so content that a
later commit removed becomes part of the source branch's history.
"""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from pathlib import Path

import pytest

from orchestrator.graph import FileStateDeclaration, FileStatePolicy
from orchestrator.graph_runtime import CommittedSecret, CommittedSecretError
from orchestrator.graph_runtime.run_history import find_committed_secrets, refuse_committed_secrets
from tests.git_repositories import git, start_repo

# Random-looking, but the same in every run.
SECRET = "KEY=" + base64.b64encode(hashlib.sha512(b"not a real key").digest()).decode() + "\n"
OTHER_SECRET = "KEY=" + base64.b64encode(hashlib.sha512(b"nor is this").digest()).decode() + "\n"


def _git(repo: Path, *args: str) -> str:
    return git(list(args), cwd=repo)


def _commit(repo: Path, files: dict[str, str | None]) -> str:
    """Commit these contents, where None deletes the file, and return the commit."""
    for name, content in files.items():
        path = repo / name
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    return _git(repo, "rev-parse", "HEAD")


def _find(repo: Path, policy: FileStatePolicy = FileStatePolicy()) -> list[CommittedSecret]:
    return list(find_committed_secrets(repo, "run", "main", policy))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with a run branch checked out, which has no commits of its own."""
    path = tmp_path / "repo"
    path.mkdir()
    start_repo(path)
    _commit(path, {".env": "MODE=test\n", "notes.txt": "old\n"})
    _git(path, "switch", "-qc", "run")
    return path


def test_a_secret_is_found_whether_or_not_a_later_commit_removed_it(repo: Path) -> None:
    first = _commit(repo, {"config/.env.local": SECRET, "work.py": "x = 1\n"})
    second = _commit(repo, {".env": OTHER_SECRET})
    _commit(repo, {"config/.env.local": None})

    assert _find(repo) == [
        CommittedSecret(path="config/.env.local", commit=first, in_result=False),
        CommittedSecret(path=".env", commit=second, in_result=True),
    ]


def test_a_secret_in_the_first_commit_of_an_unrelated_history_is_found(repo: Path) -> None:
    _git(repo, "switch", "-q", "--orphan", "separate")
    commit = _commit(repo, {".env": SECRET})
    _git(repo, "branch", "-f", "run", commit)

    assert _find(repo) == [CommittedSecret(path=".env", commit=commit, in_result=True)]


def test_a_secret_that_only_a_merge_commit_holds_is_found(repo: Path) -> None:
    _commit(repo, {"work.py": "x = 1\n"})
    _git(repo, "switch", "-q", "main")
    _commit(repo, {"other.py": "y = 1\n"})
    _git(repo, "switch", "-q", "run")
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "main")
    merge = _commit(repo, {".env": SECRET})

    assert _find(repo) == [CommittedSecret(path=".env", commit=merge, in_result=True)]


def test_what_the_source_branch_already_has_is_not_reported(repo: Path) -> None:
    """Its history already holds that content, so a merge would not add it."""
    _git(repo, "switch", "-q", "main")
    _commit(repo, {".env": SECRET})
    _git(repo, "switch", "-qC", "run")
    _commit(repo, {".env": None})
    _commit(repo, {".env": SECRET})
    # The source branch moves on, and the run takes that over with a merge.
    _git(repo, "switch", "-q", "main")
    _commit(repo, {"config/.env.local": OTHER_SECRET})
    _git(repo, "switch", "-q", "run")
    _git(repo, "merge", "-q", "--no-ff", "--no-edit", "main")

    assert _find(repo) == []


def test_harmless_content_is_not_reported(repo: Path) -> None:
    (repo / "config").mkdir()
    # A link holds a path, which can look as random as a key does.
    (repo / "config" / ".env").symlink_to("../" + SECRET.strip().replace("/", "-"))
    _commit(repo, {".env": "MODE=production\n", "notes.txt": SECRET, "work.py": "x = 1\n"})

    assert _find(repo) == []


def test_a_path_that_the_run_declares_secret_is_reported_for_any_content(repo: Path) -> None:
    commit = _commit(repo, {"private/key.txt": "short\n"})
    policy = FileStatePolicy(
        declarations=(FileStateDeclaration(pattern="private/**", classification="secret"),)
    )

    assert _find(repo, policy) == [
        CommittedSecret(path="private/key.txt", commit=commit, in_result=True)
    ]


def _graft(repo: Path, commit: str, parent: str) -> None:
    (repo / ".git" / "info" / "grafts").write_text(f"{commit} {parent}\n")


def _replacement(repo: Path, commit: str, parent: str) -> None:
    _git(repo, "replace", "--graft", commit, parent)


@pytest.mark.parametrize("hide", [_graft, _replacement], ids=["graft", "replacement"])
def test_a_commit_is_found_although_git_was_told_to_skip_it(
    repo: Path, hide: Callable[[Path, str, str], None]
) -> None:
    secret = _commit(repo, {".env.local": SECRET})
    last = _commit(repo, {".env.local": None, "work.py": "x = 1\n"})
    hide(repo, last, _git(repo, "rev-parse", "main"))
    assert _git(repo, "rev-list", "run", "^main") == last

    assert _find(repo) == [CommittedSecret(path=".env.local", commit=secret, in_result=False)]


def test_branch_names_need_not_be_ascii(repo: Path) -> None:
    _git(repo, "branch", "-m", "main", "größe")
    commit = _commit(repo, {".env": SECRET})

    assert find_committed_secrets(repo, "run", "größe", FileStatePolicy()) == (
        CommittedSecret(path=".env", commit=commit, in_result=True),
    )


def test_the_refusal_names_file_and_commit_and_says_what_to_do(repo: Path) -> None:
    commit = _commit(repo, {".env.local": SECRET})
    _commit(repo, {".env.local": None})

    with pytest.raises(CommittedSecretError) as refusal:
        refuse_committed_secrets(repo, "run", "main", FileStatePolicy())

    message = str(refusal.value)
    assert f".env.local (commit {commit[:9]})" in message
    assert "squash" in message
    assert SECRET.strip() not in message


def test_the_refusal_does_not_advise_a_squash_that_would_bring_the_secret_too(repo: Path) -> None:
    _commit(repo, {".env.local": SECRET})

    with pytest.raises(CommittedSecretError) as refusal:
        refuse_committed_secrets(repo, "run", "main", FileStatePolicy())

    assert "A squash would bring .env.local as well" in str(refusal.value)


def test_a_long_list_of_secrets_is_cut_short_in_the_message_only(repo: Path) -> None:
    _commit(repo, {f"config/{number}/.env": SECRET for number in range(8)})

    with pytest.raises(CommittedSecretError) as refusal:
        refuse_committed_secrets(repo, "run", "main", FileStatePolicy())

    assert len(refusal.value.secrets) == 8
    assert "and 3 more" in str(refusal.value)


def test_a_run_without_secrets_is_not_refused(repo: Path) -> None:
    refuse_committed_secrets(repo, "run", "main", FileStatePolicy())
    _commit(repo, {"work.py": "x = 1\n"})
    refuse_committed_secrets(repo, "run", "main", FileStatePolicy())
