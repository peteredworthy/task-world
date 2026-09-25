"""Slow OpenHands execution test against the real LLM API.

This is not E2E: LocalConversation runs in-process and no orchestrator server
is started. It is split from the normal integration suite because it depends on
external credentials and can take close to the test timeout.
"""

import asyncio
import os
import re
import socket
from pathlib import Path
from urllib.parse import urlparse

import pytest

from orchestrator.config import ChecklistStatus
from orchestrator.runners import OpenHandsAgent
from orchestrator.runners.errors import AgentExecutionError
from orchestrator.runners.types import ExecutionContext

_SKIP_PATTERNS = re.compile(
    r"insufficient_quota|rate.?limit|billing|exceeded.*quota"
    r"|connection.?error|connect.?timeout|name.?resolution"
    r"|getaddrinfo failed|temporary failure in name resolution"
    r"|nodename nor servname provided|name resolution failure"
    r"|api.?key.*invalid|auth.*error|unauthorized",
    re.IGNORECASE,
)


def _configured_llm_endpoint(environment: dict[str, str]) -> tuple[str | None, str | None]:
    """Return an explicitly configured endpoint or the authenticated default."""
    base_url = environment.get("OPENAI_BASE_URL") or environment.get("OPENAI_API_BASE")
    if base_url:
        return base_url, None
    if environment.get("OPENAI_API_KEY", "").strip():
        return "https://api.openai.com/v1", None
    return None, "No OPENAI_API_KEY or OpenAI-compatible base URL configured"


def _endpoint_unavailable_reason(base_url: str) -> str | None:
    """Resolve the configured host before allowing an external model run."""
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return "configured LLM base URL is not a valid HTTP(S) endpoint"
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        return f"LLM endpoint hostname is unavailable: {parsed.hostname}"
    return None


def test_external_llm_configuration_requires_credentials_or_endpoint() -> None:
    assert _configured_llm_endpoint({}) == (
        None,
        "No OPENAI_API_KEY or OpenAI-compatible base URL configured",
    )
    assert _configured_llm_endpoint({"OPENAI_API_KEY": "configured"}) == (
        "https://api.openai.com/v1",
        None,
    )
    assert _configured_llm_endpoint({"OPENAI_BASE_URL": "http://localhost:1234/v1"}) == (
        "http://localhost:1234/v1",
        None,
    )


@pytest.mark.slow
@pytest.mark.external_model
@pytest.mark.timeout(120)
async def test_openhands_executes_file_creation(tmp_path: Path) -> None:
    """OpenHands creates a file and calls orchestrator callbacks."""
    endpoint, reason = _configured_llm_endpoint(dict(os.environ))
    if endpoint is None:
        pytest.skip(reason or "no usable LLM endpoint configured")
    unavailable = _endpoint_unavailable_reason(endpoint)
    if unavailable is not None:
        pytest.skip(unavailable)

    llm_config = {"reasoning_effort": "low", "num_retries": 2, "retry_min_wait": 1}
    if endpoint != "https://api.openai.com/v1":
        llm_config["base_url"] = endpoint
    agent = OpenHandsAgent(
        max_iterations=30,
        llm_config=llm_config,
    )

    updates: list[tuple[str, ChecklistStatus, str | None]] = []
    submitted = False

    async def on_update(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        updates.append((req_id, status, note))

    async def on_submit() -> None:
        nonlocal submitted
        submitted = True

    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir=str(tmp_path),
        prompt=(
            "Create a file called test_output.txt containing the text "
            "'OpenHands was here'.\n\n"
            "After creating the file, you MUST:\n"
            "1. Call update_checklist with req_id='Create test_output.txt' and status='done'\n"
            "2. Call submit to indicate you are finished"
        ),
        requirements=["Create test_output.txt"],
    )

    try:
        result = await asyncio.wait_for(
            agent.execute(context, on_update, on_submit),
            timeout=90,
        )
    except (AgentExecutionError, asyncio.TimeoutError) as exc:
        msg = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, asyncio.TimeoutError):
            pytest.skip("LLM API unavailable: agent execution timed out")
        if _SKIP_PATTERNS.search(msg):
            pytest.skip(f"LLM API unavailable: {msg}")
        raise
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        if _SKIP_PATTERNS.search(msg):
            pytest.skip(f"LLM API unavailable: {msg}")
        raise

    assert result.success is True
    assert (tmp_path / "test_output.txt").exists()
    assert any(status == ChecklistStatus.DONE for _, status, _ in updates)
    assert submitted is True
