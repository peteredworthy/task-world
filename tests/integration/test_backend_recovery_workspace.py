"""Exercise the release grader against real disposable repositories and HTTP processes."""

from pathlib import Path
import subprocess

import pytest

from scripts.backend_recovery.workspace import (
    GradingError,
    baseline,
    grade_commit,
    seed_repository,
)

pytestmark = [pytest.mark.graph_qualification, pytest.mark.slow]


def _git(target: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=target, text=True).strip()


def test_frozen_baseline_runs_all_protected_cases_and_fails_a_real_assertion(
    tmp_path: Path,
) -> None:
    result = baseline()
    assert result["http"]["/"] == result["http"]["/api/files"] == 200
    checks = result["protected"]
    assert checks["count"] == 56
    assert checks["errors"] == checks["skipped"] == []
    assert "test_existing_list_still_works" in checks["passed"]
    assert "404 == 200" in checks["failed"]["test_overwrite_creates_one_version"]
    assert seed_repository(tmp_path / "second") == result["tree"]
    assert _git(tmp_path / "second", "ls-files").splitlines() == [
        "README.md",
        "SPEC.md",
        "main.py",
        "pyproject.toml",
        "static/index.html",
        "uv.lock",
    ]


def test_grade_resolves_the_committed_tree_without_executing_dirty_edits(tmp_path: Path) -> None:
    repo = tmp_path / "workspace"
    tree = seed_repository(repo)
    commit = _git(repo, "rev-parse", "HEAD")
    (repo / "main.py").write_text("raise AssertionError('dirty checkout was imported')")
    for branch, sha, expected_tree in [
        ("main", commit, "0" * 40),
        ("main", "0" * 40, tree),
        ("other", commit, tree),
    ]:
        with pytest.raises(GradingError):
            grade_commit(repo, branch=branch, commit=sha, tree=expected_tree)
    report = grade_commit(repo, branch="main", commit=commit, tree=tree)
    assert report["passed"] is False
    assert "test_existing_list_still_works" in report["protected"]["passed"]
    assert not report["app_tests"]["count"]
    assert not report["restart"]["passed"]


def test_grader_refuses_an_external_root_before_either_reset(tmp_path: Path) -> None:
    repo = tmp_path / "workspace"
    seed_repository(repo)
    # A disposable sibling contains an unrelated file. Neither reset may touch it.
    other = tmp_path / "desktop_fs"
    other.mkdir()
    sentinel = other / "keep.txt"
    sentinel.write_text("preserve")
    original = (repo / "main.py").read_text()
    for redirect_on_load in (1, 2):
        (repo / "main.py").write_text(
            original + '\nload = globals().get("load", 0) + 1\n'
            f"if load >= {redirect_on_load}: DESKTOP_FS_ROOT = Path({str(other)!r})\n"
        )
        _git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-am",
            "Set an invalid app root",
        )
        with pytest.raises(GradingError, match="desktop_fs"):
            grade_commit(
                repo,
                branch="main",
                commit=_git(repo, "rev-parse", "HEAD"),
                tree=_git(repo, "rev-parse", "HEAD^{tree}"),
            )
        assert sentinel.read_text() == "preserve"
        assert list(other.iterdir()) == [sentinel]
