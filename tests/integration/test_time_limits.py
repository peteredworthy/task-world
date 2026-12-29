"""A test that passes its time limit must end and say so, whatever code the limit interrupts."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).parents[2]
LIMIT_SECONDS = 0.5
# How long the samples wait for work that the limit has already stopped.
GUARD_SECONDS = 20

SAMPLES = f"""
import asyncio
import time

import pytest
from pydantic import BaseModel, field_serializer


class State(BaseModel):
    values: list[int]

    @field_serializer("values")
    def serialize_values(self, values):
        return [value + 1 for value in values]


STATE = State(values=list(range(50_000)))


async def wait_for_background(work):
    done = asyncio.Event()

    async def background():
        await work()
        done.set()

    task = asyncio.create_task(background())
    await asyncio.wait_for(done.wait(), timeout={GUARD_SECONDS})
    await task


async def save_state_until_it_fails():
    failed = False
    while not failed:
        try:
            STATE.model_dump(mode="json")
        except Exception:
            failed = True
        await asyncio.sleep(0)
    await asyncio.sleep({GUARD_SECONDS})


async def stay_busy():
    while True:
        await asyncio.sleep(0)


@pytest.mark.timeout(10)
def test_within_its_own_limit():
    time.sleep({LIMIT_SECONDS / 5})


def test_limit_passes_while_state_is_serialized():
    asyncio.run(wait_for_background(save_state_until_it_fails))


def test_limit_passes_in_a_background_task():
    asyncio.run(wait_for_background(stay_busy))


def test_limit_is_caught_and_the_test_still_finishes():
    try:
        time.sleep({GUARD_SECONDS})
    except BaseException:
        pass


def test_limit_is_caught_and_another_error_follows():
    try:
        time.sleep({GUARD_SECONDS})
    except BaseException:
        pass
    raise ValueError("a consequence of the lost interrupt")


@pytest.fixture
def cleanup():
    yield
    print("cleanup finished")


def test_limit_passes_in_plain_code(cleanup):
    time.sleep({GUARD_SECONDS})


@pytest.fixture
def endless_cleanup():
    yield
    time.sleep({GUARD_SECONDS})


def test_cleanup_after_a_failure_never_ends(endless_cleanup):
    raise ValueError("an ordinary failure")


@pytest.mark.timeout(10)
def test_after_the_others():
    time.sleep({LIMIT_SECONDS * 2.5})
"""


def test_a_test_ends_and_names_its_time_limit_whatever_the_limit_interrupts(tmp_path: Path) -> None:
    """The samples run with the configuration that the real suites use."""
    (tmp_path / "test_samples.py").write_text(SAMPLES)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    environment = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    environment["COLUMNS"] = "500"  # Keep the reason of a failure on its summary line.
    command = [sys.executable, "-m", "pytest", "-p", "tests.conftest", "-p", "no:cacheprovider"]
    options = ["-rA", f"--timeout={LIMIT_SECONDS}", "-c", str(tmp_path / "pytest.ini")]

    started = time.monotonic()
    finished = subprocess.run(
        [*command, *options, str(tmp_path)],
        cwd=PROJECT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
    )
    elapsed = time.monotonic() - started

    report = finished.stdout + finished.stderr
    limit = f"Failed: Timeout (>{LIMIT_SECONDS}s) from pytest-timeout."
    results = re.findall(r"^(PASSED|FAILED|ERROR) \S*::(\w+)(?: - (.*))?$", report, re.MULTILINE)
    assert sorted(results) == sorted(
        [
            ("PASSED", "test_within_its_own_limit", ""),
            ("FAILED", "test_limit_passes_while_state_is_serialized", limit),
            ("FAILED", "test_limit_passes_in_a_background_task", limit),
            ("FAILED", "test_limit_is_caught_and_the_test_still_finishes", limit),
            ("FAILED", "test_limit_is_caught_and_another_error_follows", limit),
            ("FAILED", "test_limit_passes_in_plain_code", limit),
            (
                "FAILED",
                "test_cleanup_after_a_failure_never_ends",
                "ValueError: an ordinary failure",
            ),
            ("ERROR", "test_cleanup_after_a_failure_never_ends", limit),
            ("PASSED", "test_after_the_others", ""),
        ]
    ), report
    assert "cleanup finished" in report
    assert elapsed < GUARD_SECONDS
