"""Start the longest tests first, so that no worker is left alone with one at the end.

``test_costs.json`` maps a unit of work to its seconds. It lists only units of two
seconds or more: an xdist group, one long test, or the other tests of a file.
A unit that is missing still runs, after the listed ones. Refresh the entries of
the files in a run with ``uv run pytest --record-test-costs <paths>``.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

import pytest
from xdist.remote import Producer
from xdist.scheduler import LoadGroupScheduling

COSTS_FILE = Path(__file__).with_name("test_costs.json")
_LISTED_SECONDS = 2.0


def worker_count(cpus: int) -> int:
    """Return how many workers ``-n auto`` starts on a machine with ``cpus`` CPUs.

    With many CPUs, two stay free for the controller and the system: on a 10-CPU
    Mac, 8 workers finish sooner than 10. On a small machine two are too much to
    give up. GitHub's have 4, so its jobs would run at half speed.
    """
    return cpus - 2 if cpus >= 8 else max(1, cpus)


def load_costs() -> dict[str, float]:
    return json.loads(COSTS_FILE.read_text())


def work_unit(node_id: str, costs: Mapping[str, float]) -> str:
    """Return what must stay on one worker: a group, a listed test, or a file."""
    if node_id.rfind("@") > node_id.rfind("]"):
        return node_id.rpartition("@")[2]
    return node_id if node_id in costs else node_id.partition("::")[0]


def updated_costs(costs: Mapping[str, float], seconds: Mapping[str, float]) -> dict[str, float]:
    """Replace the entries of every file and group measured in ``seconds``.

    A key is a test, or the file or group whose shared time it holds.
    """
    long_tests = {node_id: 0.0 for node_id, cost in seconds.items() if cost >= _LISTED_SECONDS}
    measured: Counter[str] = Counter()
    for node_id, cost in seconds.items():
        measured[work_unit(node_id, long_tests)] += cost
    replaced = {work_unit(node_id, {}) for node_id in seconds}
    kept = {unit: cost for unit, cost in costs.items() if work_unit(unit, {}) not in replaced}
    listed = {unit: round(cost, 1) for unit, cost in measured.items() if cost >= _LISTED_SECONDS}
    return dict(sorted((kept | listed).items()))


class LongestFirstScheduling(LoadGroupScheduling):
    """xdist's group scheduling with whole files, except for listed long tests."""

    def __init__(self, config: pytest.Config, log: Producer) -> None:
        super().__init__(config, log)
        self._costs = load_costs()

    def _split_scope(self, nodeid: str) -> str:
        return work_unit(nodeid, self._costs)


class CostRecorder:
    """Write the measured costs of a finished run."""

    def __init__(self) -> None:
        self._seconds: Counter[str] = Counter()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        # Setup may build a fixture for the whole file, so it cannot make a test long.
        unit = report.nodeid if report.when == "call" else work_unit(report.nodeid, {})
        self._seconds[unit] += report.duration

    def pytest_sessionfinish(self) -> None:
        costs = updated_costs(load_costs(), self._seconds)
        COSTS_FILE.write_text(json.dumps(costs, indent=1) + "\n")
