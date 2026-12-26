"""Run the opt-in test groups on main, and speak up only when something is wrong.

No commit hook runs `make test-slow` or `make test-codex-e2e`, and CI runs them
only on a push, so their failures can go unseen for months. A macOS launch agent
runs this file every night; AGENTS.md says how to run or remove it.

The tests run in a separate clone, so the main checkout and whatever is being
edited there are never touched. A commit that has passed is not tested again. One
that has not is tested, and reported, every night until it passes.
"""

import argparse
import os
import re
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

SETUP = ("uv", "sync", "--locked", "--quiet")
SUITES: Mapping[str, Sequence[str]] = {
    # caffeinate keeps the Mac awake for the length of the run.
    "make test-slow": ("caffeinate", "-i", "make", "test-slow"),
    "make test-codex-e2e": ("caffeinate", "-i", "make", "test-codex-e2e"),
}
TIME_LIMIT_SECONDS = 30 * 60
SHOWN_FAILURES = 6

# Git hooks set GIT_DIR and friends, which would point these commands at another repository.
_ENVIRONMENT = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def run_nightly(
    source: Path,
    home: Path,
    alert: Callable[[str], None],
    *,
    setup: Sequence[str] = SETUP,
    suites: Mapping[str, Sequence[str]] = SUITES,
) -> None:
    """Test the main branch of `source` unless its commit has already passed."""
    try:
        home.mkdir(parents=True, exist_ok=True)
        passed = home / "passed-commit"
        commit = _git(source, "rev-parse", "--verify", "main^{commit}")
        if passed.exists() and passed.read_text() == commit:
            return
        checkout = _checkout(source, home / "checkout", commit)
        log = home / "latest.log"
        log.write_text(f"main is at {commit}\n")
        code, output = _run(setup, checkout, log)
        if code != 0:
            raise RuntimeError(f"{' '.join(setup)} failed: {output.strip()[-300:]}")
        failures = [
            failure
            for name, command in suites.items()
            for failure in _failures(name, *_run(command, checkout, log))
        ]
    except Exception as exc:
        alert(f"The nightly tests could not run.\n\n{exc}")
        return
    if not failures:
        passed.write_text(commit)
        return
    shown = "\n".join(failures[:SHOWN_FAILURES])
    more = len(failures) - SHOWN_FAILURES
    alert(
        f"{len(failures)} nightly test failure(s) on main at {commit[:9]}:\n\n{shown}"
        + (f"\nand {more} more" if more > 0 else "")
    )


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        capture_output=True,
        text=True,
        env=_ENVIRONMENT,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {arguments[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _checkout(source: Path, checkout: Path, commit: str) -> Path:
    """Bring this script's own clone to `commit`, without leftovers of the last run."""
    if not (checkout / ".git").is_dir():
        _git(source, "clone", "--quiet", "--no-checkout", str(source), str(checkout))
    _git(checkout, "fetch", "--quiet", "origin", "main")
    _git(checkout, "checkout", "--quiet", "--force", "--detach", commit)
    _git(checkout, "clean", "--quiet", "--force", "-d")
    return checkout


def _run(command: Sequence[str], directory: Path, log: Path) -> tuple[int | None, str]:
    """Return the exit code, or None after the time limit, and add the output to the log."""
    start = log.stat().st_size
    with log.open("ab") as stream:
        process = subprocess.Popen(
            command,
            cwd=directory,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            env=_ENVIRONMENT,
            start_new_session=True,
        )
        try:
            code = process.wait(TIME_LIMIT_SECONDS)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            code = None
    return code, log.read_bytes()[start:].decode(errors="replace")


def _failures(name: str, code: int | None, output: str) -> list[str]:
    if code == 0:
        return []
    # pytest-xdist adds "@group" to the names of grouped tests.
    tests = re.findall(r"^(?:FAILED|ERROR) (tests/[^\s@]+)", output, re.MULTILINE)
    if code is None:
        return [*tests, f"{name} did not finish within {TIME_LIMIT_SECONDS // 60} minutes"]
    return tests or [f"{name} stopped with exit code {code}"]


def _show_dialog(message: str, log: Path) -> None:
    """Leave a dialog on screen until it is answered, for at most 20 hours."""
    script = (
        "on run argv",
        'display dialog (item 1 of argv) with title "Task World nightly tests" '
        'buttons {"Open log", "OK"} default button "OK" with icon caution '
        "giving up after 72000",
        "end run",
    )
    lines = [part for line in script for part in ("-e", line)]
    answer = subprocess.run(["osascript", *lines, message], capture_output=True, text=True)
    if "Open log" in answer.stdout:
        subprocess.run(["open", "-t", str(log)])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--home", type=Path, default=Path.home() / ".cache/task-world-nightly")
    options = parser.parse_args()
    home: Path = options.home
    run_nightly(options.source, home, lambda message: _show_dialog(message, home / "latest.log"))


if __name__ == "__main__":
    main()
