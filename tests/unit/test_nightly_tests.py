"""The nightly run tests main, stays quiet when it passes, and repeats itself until it does."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.nightly_tests import run_nightly
from tests.git_repositories import commit_file, git, init_repo

# Fails, naming a test as pytest does, unless the tested commit holds "good".
CHECK = """
echo ran >> "$0"
grep -q good state.txt && exit 0
echo "FAILED tests/unit/test_a.py::test_b[x]@group - assert 1 == 2"
exit 1
"""


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "source"
    init_repo(path)
    commit_file(path, "state.txt", "good", "Good")
    return path


def _night(
    source: Path, home: Path, *, setup: tuple[str, ...] = ("true",), check: str = CHECK
) -> list[str]:
    alerts: list[str] = []
    suites = {"make check": ("sh", "-c", check, str(home / "runs"))}
    run_nightly(source, home, alerts.append, setup=setup, suites=suites)
    return alerts


def _runs(home: Path) -> int:
    return len((home / "runs").read_text().splitlines())


def test_a_passing_commit_is_tested_once_and_never_reported(source: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"

    assert _night(source, home) == _night(source, home) == []
    assert _runs(home) == 1

    commit_file(source, "other.txt", "new", "Move main")
    assert _night(source, home) == []
    assert _runs(home) == 2


def test_only_what_is_committed_on_main_is_tested(source: Path, tmp_path: Path) -> None:
    git(["checkout", "-b", "work"], cwd=source)
    commit_file(source, "state.txt", "bad", "Unfinished work")
    (source / "state.txt").write_text("worse")

    assert _night(source, tmp_path / "home") == []
    assert (source / "state.txt").read_text() == "worse"


def test_a_failure_is_reported_every_night_until_main_passes(source: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"
    commit = commit_file(source, "state.txt", "bad", "Break it")

    first, second = _night(source, home), _night(source, home)

    assert first == second
    assert len(first) == 1
    assert "1 nightly test failure" in first[0]
    assert commit[:9] in first[0]
    assert "tests/unit/test_a.py::test_b[x]\n" in first[0] + "\n"
    assert "test_b[x]" in (home / "latest.log").read_text()

    commit_file(source, "state.txt", "good", "Mend it")
    assert _night(source, home) == []


def test_a_group_that_dies_without_naming_a_test_is_reported(source: Path, tmp_path: Path) -> None:
    alerts = _night(source, tmp_path / "home", check="exit 3")

    assert len(alerts) == 1
    assert "make check stopped with exit code 3" in alerts[0]


def test_a_night_that_cannot_run_is_reported_and_tried_again(source: Path, tmp_path: Path) -> None:
    home = tmp_path / "home"

    alerts = _night(source, home, setup=("sh", "-c", "echo no network; exit 1"))
    assert len(alerts) == 1
    assert "could not run" in alerts[0]
    assert "no network" in alerts[0]

    assert _night(source, home) == []
    assert _runs(home) == 1

    assert "could not run" in _night(tmp_path / "missing", home)[0]


def test_git_hook_settings_do_not_redirect_it_to_another_repository(
    source: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    init_repo(other)
    (other / "README.md").write_text("edited")
    program = (
        "import sys; from pathlib import Path; from scripts.nightly_tests import run_nightly;"
        "run_nightly(Path(sys.argv[1]), Path(sys.argv[2]), print, setup=('true',),"
        " suites={'check': ('grep', '-q', 'good', 'state.txt')})"
    )
    hook = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}

    result = subprocess.run(
        [sys.executable, "-c", program, str(source), str(tmp_path / "home")],
        cwd=Path(__file__).parents[2],
        env={**os.environ, **hook},
        capture_output=True,
        text=True,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (other / "README.md").read_text() == "edited"
