"""Slow CLIAgent checks against real external CLI agents.

These are not E2E tests: they exercise one runner against real Claude/Codex
CLI binaries, without a running orchestrator server.
"""

import shutil
import json
import os
import re
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from orchestrator.config import ChecklistStatus
from orchestrator.config.models import NudgerConfig
from orchestrator.runners import CLIAgent
from orchestrator.runners.types import ChecklistUpdateCallback, ExecutionContext, SubmitCallback

pytestmark = [
    pytest.mark.external_model,
    pytest.mark.skipif(
        os.getenv("ORCHESTRATOR_RUN_EXTERNAL_MODEL_TESTS") != "1",
        reason="external model tests require explicit ORCHESTRATOR_RUN_EXTERNAL_MODEL_TESTS=1",
    ),
]


def _claude_is_authenticated() -> bool:
    if shutil.which("claude") is None:
        return False
    try:
        result = subprocess.run(
            ["claude", "auth", "status"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        status = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return False
    return status.get("loggedIn") is True


def _codex_is_authenticated() -> bool:
    if shutil.which("codex") is None:
        return False
    try:
        result = subprocess.run(
            ["codex", "login", "status"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    status = (result.stdout + "\n" + result.stderr).lower()
    not_logged_in = re.search(r"\bnot\b.{0,40}\blogged in\b", status, flags=re.DOTALL)
    return result.returncode == 0 and "logged in" in status and not not_logged_in


_needs_claude = pytest.mark.skipif(
    not _claude_is_authenticated(), reason="authenticated claude CLI not available"
)
_needs_codex = pytest.mark.skipif(
    not _codex_is_authenticated(), reason="authenticated codex CLI not available"
)


def _make_context(working_dir: str, prompt: str = "hello") -> ExecutionContext:
    return ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir=working_dir,
        prompt=prompt,
        requirements=["R1"],
    )


def _noop_callbacks() -> tuple[ChecklistUpdateCallback, SubmitCallback]:
    async def on_update(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        pass

    async def on_submit() -> None:
        pass

    return on_update, on_submit


@pytest.mark.slow
@pytest.mark.timeout(120)
@_needs_claude
async def test_claude_creates_file(tmp_path: Path) -> None:
    """Claude CLI creates a file when asked."""
    agent = CLIAgent(
        command="claude",
        model="claude-haiku-4-5-20251001",
        args=[
            "-p",
            "--dangerously-skip-permissions",
            f"Create a file called hello.txt in {tmp_path} with the content 'hello from claude'. "
            "Do not output anything else.",
        ],
        nudger_config=NudgerConfig(output_timeout=timedelta(seconds=120)),
    )
    on_update, on_submit = _noop_callbacks()

    result = await agent.execute(_make_context(working_dir=str(tmp_path)), on_update, on_submit)

    assert result.success is True
    assert (tmp_path / "hello.txt").exists()


@pytest.mark.slow
@pytest.mark.timeout(120)
@_needs_codex
async def test_codex_creates_file(tmp_path: Path) -> None:
    """Codex CLI creates a file when asked."""
    agent = CLIAgent(
        command="codex",
        model="gpt-5.2-codex",
        args=[
            "exec",
            "--dangerously-bypass-approvals-and-sandbox",
            f"Create a file called hello.txt in {tmp_path} with the content 'hello from codex'. "
            "Do not output anything else.",
        ],
        nudger_config=NudgerConfig(output_timeout=timedelta(seconds=120)),
    )
    on_update, on_submit = _noop_callbacks()

    result = await agent.execute(_make_context(working_dir=str(tmp_path)), on_update, on_submit)

    assert result.success is True
    assert (tmp_path / "hello.txt").exists()


@pytest.mark.slow
@pytest.mark.timeout(120)
@_needs_claude
async def test_claude_simple_output(tmp_path: Path) -> None:
    """Claude CLI prints a specific string when asked."""
    agent = CLIAgent(
        command="claude",
        model="claude-haiku-4-5-20251001",
        args=[
            "-p",
            "--dangerously-skip-permissions",
            "Print exactly the text 'ORCHESTRATOR_TEST_OK' and nothing else.",
        ],
        nudger_config=NudgerConfig(output_timeout=timedelta(seconds=120)),
    )
    on_update, on_submit = _noop_callbacks()

    result = await agent.execute(_make_context(working_dir=str(tmp_path)), on_update, on_submit)

    assert result.success is True
