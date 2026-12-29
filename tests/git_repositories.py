"""Disposable Git repositories and commands shared by unit and integration tests.

All helpers strip GIT_* environment variables before running git commands
to prevent test operations from leaking into the main project's .git config
(GIT_DIR is set in the environment when tests run under pre-commit hooks).
"""

import os
import shutil
import subprocess
import tempfile
from functools import cache
from pathlib import Path

GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
GIT_ENV["PRE_COMMIT_ALLOW_NO_CONFIG"] = "1"
GIT_GLOBAL_CONFIG = Path(__file__).with_name("gitconfig")
GIT_ENV["GIT_CONFIG_GLOBAL"] = str(GIT_GLOBAL_CONFIG)
_PATH_ENTRIES = [
    path
    for path in GIT_ENV.get("PATH", "").split(os.pathsep)
    if path and "orchestrator-git-wrapper-bin" not in path
]
for required in ("/usr/bin", "/usr/local/bin", "/bin"):
    if required not in _PATH_ENTRIES:
        _PATH_ENTRIES.append(required)
GIT_ENV["PATH"] = os.pathsep.join(_PATH_ENTRIES)
GIT_BIN = shutil.which("git", path=GIT_ENV["PATH"]) or "/usr/bin/git"

_CONFIG = """
[user]
\temail = test@test.com
\tname = Test
# Automatic maintenance would start a second process after every commit.
[gc]
\tauto = 0
[maintenance]
\tauto = false
"""


def git(args: list[str], cwd: Path) -> str:
    """Run a git command and return stdout."""
    result = subprocess.run(
        # `-C` with inherited descriptors lets Python spawn instead of fork.
        [GIT_BIN, "-C", str(cwd), *args],
        close_fds=False,
        check=True,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    )
    return result.stdout.strip()


def commit_file(path: Path, filename: str, content: str, message: str) -> str:
    """Write a file, stage it, commit it, and return the commit SHA."""
    (path / filename).write_text(content)
    git(["add", filename], cwd=path)
    git(["commit", "-m", message], cwd=path)
    return git(["rev-parse", "HEAD"], cwd=path)


@cache
def _template(readme: str | None) -> "tempfile.TemporaryDirectory[str]":
    """One repository per content for this process, removed when the process exits."""
    directory = tempfile.TemporaryDirectory(prefix="orchestrator-test-repo-")
    path = Path(directory.name)
    if readme is not None:
        start_repo(path)
        commit_file(path, "README.md", readme, "Initial commit")
        return directory
    git(["init", "--initial-branch=main", "--template="], cwd=path)
    for name in ("hooks", "info"):
        (path / ".git" / name).mkdir()
    with (path / ".git" / "config").open("a") as config:
        config.write(_CONFIG)
    return directory


def start_repo(path: Path) -> None:
    """Make ``path`` a repository without commits, keeping files already there."""
    shutil.copytree(_template(None).name, path, dirs_exist_ok=True)


def init_repo(path: Path, readme: str = "# Test\n") -> None:
    """Make ``path`` a repository with ``readme`` committed on main."""
    shutil.copytree(_template(readme).name, path, dirs_exist_ok=True)
