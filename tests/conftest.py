"""Shared test fixtures and configuration."""

from __future__ import annotations

import gc
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path
from collections.abc import Generator
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest
from dotenv import load_dotenv

from tests import time_limits
from tests.git_repositories import GIT_GLOBAL_CONFIG
from tests.qualification_audit import audit_qualification_nodes
from tests.scheduling import CostRecorder, LongestFirstScheduling, load_costs, work_unit

if TYPE_CHECKING:
    from xdist.remote import Producer

    from orchestrator.workflow import WorkflowEvent

# Load .env before test collection so that skipif conditions
# (e.g. os.getenv("OPENAI_API_KEY")) see the values.
load_dotenv()

# Pytest owns host logging. Optional OpenHands SDK imports can occur during test
# collection, before fixtures can isolate them; its default auto-configuration
# rewrites existing WARNING loggers (including SQLAlchemy) to INFO. Opt out
# through the SDK's supported flag to preserve Pytest's root/SQL logging setup.
os.environ["LOG_AUTO_CONFIG"] = "false"
# The SDK's LiteLLM otherwise downloads its model price list on import.
os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"


def _put_real_git_before_shim() -> None:
    """Put Apple's developer tools ahead of the ``/usr/bin`` shims that launch them.

    On macOS ``/usr/bin/git`` locates and then executes the real binary, which
    costs about 11 ms of CPU per process. The suite starts thousands of them.
    The shims resolve to this same directory, so tool selection is unchanged.
    xdist workers inherit the result and skip the lookup.
    """
    entries = os.environ.get("PATH", "").split(os.pathsep)
    if sys.platform != "darwin" or "PYTEST_XDIST_WORKER" in os.environ:
        return
    found = subprocess.run(["/usr/bin/xcrun", "-f", "git"], capture_output=True, text=True)
    if found.returncode != 0:
        return
    tools = os.path.dirname(found.stdout.strip())
    position = entries.index("/usr/bin") if "/usr/bin" in entries else len(entries)
    if tools not in entries:
        os.environ["PATH"] = os.pathsep.join([*entries[:position], tools, *entries[position:]])


_put_real_git_before_shim()


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """Return optimal worker count for this machine.

    pytest-xdist's -n auto uses cpu_count() workers, which on a 10-CPU
    machine spawns 10 workers + 1 controller = 11 processes — causing CPU
    over-subscription and ~1.5s overhead from context switching.
    Using cpu_count - 2 keeps one CPU free for the controller and OS,
    improving throughput by ~1.5s on a 10-CPU M1 Mac.
    """
    return max(1, multiprocessing.cpu_count() - 2)


_GIT_ENV_VARS = (
    "GIT_CEILING_DIRECTORIES",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)


@pytest.fixture(autouse=True, scope="session")
def _isolate_git_session_path() -> Generator[None, None, None]:
    """Isolate module fixtures from hook Git state, the runner wrapper and user settings.

    A project-installed git wrapper is present in PATH and blocks `git init` in
    test repos during local execution. Hook-provided Git variables must also be
    removed before module-scoped fixtures create their disposable repositories.
    The user's own Git configuration is left out, so that tests cannot rely on it.
    """
    previous_path = os.environ.get("PATH")
    previous_git = {
        name: os.environ.pop(name, None) for name in (*_GIT_ENV_VARS, "GIT_CONFIG_GLOBAL")
    }
    os.environ["GIT_CONFIG_GLOBAL"] = str(GIT_GLOBAL_CONFIG)
    path_entries = [
        path
        for path in os.environ.get("PATH", "").split(os.pathsep)
        if path and "orchestrator-git-wrapper-bin" not in path
    ]
    for required in ("/usr/bin", "/usr/local/bin", "/bin"):
        if required not in path_entries:
            path_entries.append(required)
    os.environ["PATH"] = os.pathsep.join(path_entries)
    try:
        yield
    finally:
        if previous_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = previous_path
        for name, value in previous_git.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@pytest.fixture(autouse=True)
def _isolate_git(tmp_path_factory: pytest.TempPathFactory) -> Generator[None, None, None]:
    """Isolate git operations from the project repo and pre-commit state.

    Under pytest-xdist (especially inside pre-commit hooks), git env vars
    like ``GIT_INDEX_FILE``, ``GIT_DIR``, ``GIT_AUTHOR_NAME`` etc. leak
    into subprocess calls, causing index errors or wrong author names.
    Clearing them ensures each test's temp repo is fully self-contained.
    """
    vars_to_restore = _GIT_ENV_VARS
    previous = {name: os.environ.get(name) for name in vars_to_restore}
    previous["PATH"] = os.environ.get("PATH")
    previous["ORCHESTRATOR_RUN_WORKTREE"] = os.environ.get("ORCHESTRATOR_RUN_WORKTREE")
    previous["ORCHESTRATOR_RUN_BRANCH"] = os.environ.get("ORCHESTRATOR_RUN_BRANCH")

    path_entries = [
        path
        for path in os.environ.get("PATH", "").split(os.pathsep)
        if path and "orchestrator-git-wrapper-bin" not in path
    ]
    if "/usr/bin" not in path_entries:
        path_entries.append("/usr/bin")
    if "/usr/local/bin" not in path_entries:
        path_entries.append("/usr/local/bin")
    if "/bin" not in path_entries:
        path_entries.append("/bin")
    os.environ["PATH"] = os.pathsep.join(path_entries)

    os.environ.pop("ORCHESTRATOR_RUN_WORKTREE", None)
    os.environ.pop("ORCHESTRATOR_RUN_BRANCH", None)
    os.environ["GIT_CEILING_DIRECTORIES"] = str(tmp_path_factory.getbasetemp())
    for var in vars_to_restore:
        os.environ.pop(var, None)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                if name == "PATH":
                    os.environ.pop(name, None)
                else:
                    os.environ.pop(name, None)
            else:
                os.environ[name] = value


# ---------------------------------------------------------------------------
# --run-slow / --run-e2e flags: skip expensive tests unless explicitly opted in
# ---------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--record-test-costs",
        action="store_true",
        default=False,
        help="Update tests/test_costs.json, which decides the tests that start first",
    )
    parser.addoption(
        "--audit-graph-qualification",
        action="store_true",
        default=False,
        help="Require critical graph qualification cases and reject external-model cases",
    )
    parser.addoption(
        "--unit-files-with",
        metavar="TEXT",
        help="Of tests/unit, collect only the files that contain TEXT, such as a marker",
    )
    parser.addoption(
        "--run-slow",
        action="store_true",
        default=False,
        help="Run tests marked @pytest.mark.slow (external tools or deterministic repository-wide analyses)",
    )
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="Run tests marked @pytest.mark.e2e (full process/network workflows)",
    )


def pytest_xdist_make_scheduler(
    config: pytest.Config, log: Producer
) -> LongestFirstScheduling | None:
    return LongestFirstScheduling(config, log) if config.option.dist == "loadgroup" else None


def pytest_configure(config: pytest.Config) -> None:
    """Enforce time limits, record test costs and let --run-slow/--run-e2e relax the markers."""
    config.pluginmanager.register(time_limits)
    if config.getoption("--record-test-costs") and not hasattr(config, "workerinput"):
        config.pluginmanager.register(CostRecorder())
    default_markexpr = "not slow and not e2e"
    if config.option.markexpr != default_markexpr:
        return

    run_slow = config.getoption("--run-slow")
    run_e2e = config.getoption("--run-e2e")
    if run_slow and run_e2e:
        config.option.markexpr = ""
    elif run_slow:
        config.option.markexpr = "not e2e"
    elif run_e2e:
        config.option.markexpr = "not slow"


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool:
    """Avoid importing split-out expensive suites and unit files that are not wanted."""
    tests_root = Path(str(config.rootpath)).resolve() / "tests"
    try:
        relative = collection_path.resolve().relative_to(tests_root)
    except ValueError:
        return False

    if not relative.parts:
        return False
    suite = relative.parts[0]
    if suite == "slow" and not config.getoption("--run-slow"):
        return True
    if suite == "e2e" and not config.getoption("--run-e2e"):
        return True
    wanted = config.getoption("--unit-files-with")
    if wanted and suite == "unit" and collection_path.match("test_*.py"):
        return wanted not in collection_path.read_text()
    return False


@pytest.hookimpl(wrapper=True)
def pytest_collection() -> Generator[None, object, object]:
    """Spend less on garbage collection: what collecting tests builds stays alive."""
    gc.disable()
    try:
        return (yield)
    finally:
        gc.freeze()
        gc.set_threshold(20_000, 20, 100)
        gc.enable()


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> Generator[None, None, None]:
    skip_slow = pytest.mark.skip(reason="needs --run-slow to run")
    skip_e2e = pytest.mark.skip(reason="needs --run-e2e to run")
    for item in items:
        if (
            item.path.name.startswith("test_graph_fr")
            and item.path.name.endswith("_acceptance.py")
            and "graph_qualification" not in item.keywords
        ):
            item.add_marker(pytest.mark.slow)
        if "slow" in item.keywords and not config.getoption("--run-slow"):
            item.add_marker(skip_slow)
        if "e2e" in item.keywords and not config.getoption("--run-e2e"):
            item.add_marker(skip_e2e)
    yield
    if hasattr(config, "workerinput"):
        # The scheduler hands out work in collection order.
        costs = load_costs()
        items.sort(key=lambda item: -costs.get(work_unit(item.nodeid, costs), 0))


@pytest.hookimpl(tryfirst=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    if not session.config.getoption("--audit-graph-qualification"):
        return
    # Workers see "@group" after the node ID of a grouped test.
    selected = {
        item.nodeid.partition("@")[0]: item
        for item in session.items
        if item.get_closest_marker("graph_qualification")
    }
    errors = audit_qualification_nodes(
        selected,
        external_model_node_ids={
            node_id
            for node_id, item in selected.items()
            if item.get_closest_marker("external_model")
        },
        skipped_node_ids={
            node_id for node_id, item in selected.items() if item.get_closest_marker("skip")
        },
    )
    if errors:
        # A failed collection report also reaches the controller of an xdist run.
        report = pytest.CollectReport("graph qualification audit", "failed", "\n".join(errors), [])
        session.config.hook.pytest_collectreport(report=report)


class FakeClock:
    """Deterministic clock for testing."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now = self._now + delta


class CollectingEmitter:
    """Event emitter that collects events for assertion."""

    def __init__(self) -> None:
        self.events: list[WorkflowEvent] = []

    def emit(self, event: WorkflowEvent) -> None:
        self.events.append(event)


@pytest.fixture
def fake_clock() -> FakeClock:
    """Fake clock for deterministic tests."""
    return FakeClock()
