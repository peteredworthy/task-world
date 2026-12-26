"""Git hook state must not leak into module-scoped test repositories."""

import os
from pathlib import Path
import subprocess

import pytest

from orchestrator.git import get_head_tree
from tests.forked_python import ForkedPython

pytestmark = pytest.mark.xdist_group("forked_python_2")


@pytest.fixture(scope="module")
def module_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Made with plain Git commands, which obey a hook's variables if any are left."""
    repo = tmp_path_factory.mktemp("module-repo")
    (repo / "README.md").write_text("# tmp repo\n")
    author = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
    for command in (("init",), ("add", "README.md"), (*author, "commit", "-m", "init")):
        subprocess.run(["git", *command], cwd=repo, check=True, capture_output=True, text=True)
    return repo


def test_module_repository_has_its_own_history(module_repo: Path) -> None:
    """The next test runs this one inside a Git hook's environment."""
    assert (module_repo / ".git").is_dir()
    committed = subprocess.run(
        ["git", "show", "HEAD:README.md"],
        cwd=module_repo,
        capture_output=True,
        text=True,
        check=True,
    )
    assert committed.stdout == "# tmp repo\n"
    assert get_head_tree(module_repo)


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
    inner = f"{__file__}::{test_module_repository_has_its_own_history.__name__}"
    child = ForkedPython(
        "import os, sys, pytest\n"
        "os.chdir(sys.argv[1])\n"
        "sys.exit(pytest.main(['-n', '0', '--timeout=0', '-q', sys.argv[2]]))",
        Path(__file__).resolve().parents[2],
        inner,
        env=environment,
        log=tmp_path / "pytest.log",
    )
    assert child.join(60) == 0, child.output()
    assert "1 passed" in child.output()
    assert not (hook_repo / "README.md").exists()
    refs = subprocess.run(
        ["git", "for-each-ref"], cwd=hook_repo, capture_output=True, text=True, check=True
    )
    assert refs.stdout == ""
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=hook_repo,
        capture_output=True,
        text=True,
        check=True,
    )
    assert status.stdout == ""
