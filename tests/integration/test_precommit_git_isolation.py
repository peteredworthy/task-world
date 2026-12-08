"""Git hook state must not leak into module-scoped test repositories."""

import os
from pathlib import Path
import subprocess


def test_module_fixture_uses_its_own_repository_under_git_hook_environment(
    tmp_path: Path,
) -> None:
    hook_repo = tmp_path / "hook-repo"
    hook_repo.mkdir()
    subprocess.run(
        ["git", "init", "-b", "main", str(hook_repo)],
        check=True,
        capture_output=True,
        text=True,
    )
    environment = os.environ.copy()
    for name in ("PYTEST_CURRENT_TEST", "PYTEST_XDIST_WORKER", "PYTEST_XDIST_TESTRUNUID"):
        environment.pop(name, None)
    environment.update(
        {
            "GIT_DIR": str(hook_repo / ".git"),
            "GIT_WORK_TREE": str(hook_repo),
            "GIT_INDEX_FILE": str(hook_repo / ".git" / "index"),
        }
    )
    result = subprocess.run(
        [
            "uv",
            "run",
            "pytest",
            "-n",
            "0",
            "--timeout=0",
            "-q",
            "tests/integration/test_planner_unit_runtime.py::"
            "test_planner_worker_checkpoint_continues_without_spending_a_review_revision",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (hook_repo / "README.md").exists()
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=hook_repo,
        capture_output=True,
        text=True,
        check=True,
    )
    assert status.stdout == ""
