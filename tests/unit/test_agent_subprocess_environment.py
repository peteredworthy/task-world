from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from orchestrator.runners.environment import build_agent_subprocess_env

REPO_ROOT = Path(__file__).resolve().parents[2]


def _agent_git(checkout: Path, temp: Path) -> subprocess.CompletedProcess[str]:
    """Run ``git --version`` as an agent started from ``checkout`` would."""
    module = checkout / "src/orchestrator/runners/environment.py"
    build = (
        "import runpy, sys; build = runpy.run_path(sys.argv[1])['build_agent_subprocess_env'];"
        "print(build({'PATH': '/usr/bin:/bin'})['PATH'])"
    )
    path = subprocess.run(
        [sys.executable, "-I", "-S", "-c", build, str(module)],
        env={"TMPDIR": str(temp)},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return subprocess.run(
        ["/bin/sh", "-c", "git --version"], env={"PATH": path}, capture_output=True, text=True
    )


def test_deleting_a_checkout_leaves_the_git_wrapper_of_another_in_place(tmp_path: Path) -> None:
    """Checkouts of one user share a temp directory."""
    temp, deleted = tmp_path / "temp", tmp_path / "deleted"
    temp.mkdir()
    for file in ("src/orchestrator/runners/environment.py", "scripts/worktree/git-wrapper.sh"):
        (deleted / file).parent.mkdir(parents=True)
        shutil.copy2(REPO_ROOT / file, deleted / file)

    assert "git-wrapper" in _agent_git(deleted, temp).stderr
    shutil.rmtree(deleted)

    assert "git-wrapper" in _agent_git(REPO_ROOT, temp).stderr


def test_build_agent_subprocess_env_isolates_host_git_config() -> None:
    env = build_agent_subprocess_env(
        base_env={"PATH": os.defpath},
        run_worktree="/tmp/run-worktree",
        expected_run_branch="orchestrator/run-test",
    )

    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_AUTHOR_NAME"] == "Orchestrator Agent"
    assert env["GIT_AUTHOR_EMAIL"] == "orchestrator@local"
    assert env["GIT_COMMITTER_NAME"] == "Orchestrator Agent"
    assert env["GIT_COMMITTER_EMAIL"] == "orchestrator@local"
    assert env["ORCHESTRATOR_RUN_WORKTREE"] == "/tmp/run-worktree"
    assert env["ORCHESTRATOR_RUN_BRANCH"] == "orchestrator/run-test"
