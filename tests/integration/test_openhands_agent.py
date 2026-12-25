"""Integration tests for OpenHands agent.

Error-path tests that only need the SDK installed run here. Live execution
coverage that requires OPENAI_API_KEY lives in tests/slow.

LocalConversation runs entirely in-process — no remote server required.
"""

import os
import asyncio
import threading
from pathlib import Path

import pytest

from orchestrator.runners.errors import AgentNotAvailableError
from orchestrator import runners
from orchestrator.runners.types import ExecutionContext
from orchestrator.config import ChecklistStatus
from orchestrator.graph_runtime.process_ownership import (
    ExecutionCancellation,
    RunnerOwnedProcessRegistry,
)

# Reading an OpenHands name from runners loads the SDK, which takes over a second.
# Do it while a test runs, not on import, and keep those tests on one worker.
pytestmark = pytest.mark.xdist_group("openhands-sdk")


def _make_context() -> ExecutionContext:
    return ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp",
        prompt="test",
        requirements=["R1"],
    )


async def _noop_update(req_id: str, status: ChecklistStatus, note: str | None) -> None:
    pass


async def _noop_submit() -> None:
    pass


# --- Error-path tests (SDK installed, no server needed) ---


@pytest.mark.skipif(
    "not runners._SDK_AVAILABLE",
    reason="OpenHands SDK is required to exercise the missing-API-key path",
)
async def test_openhands_missing_api_key_raises() -> None:
    """Missing API key raises AgentNotAvailableError."""
    # Temporarily remove OPENAI_API_KEY so the fallback in __init__ also
    # returns empty (api_key="" is falsy, so it falls back to os.environ).
    saved = os.environ.pop("OPENAI_API_KEY", None)
    try:
        agent = runners.OpenHandsAgent(api_key="")

        with pytest.raises(AgentNotAvailableError, match="OPENAI_API_KEY"):
            await agent.execute(_make_context(), _noop_update, _noop_submit)
    finally:
        if saved is not None:
            os.environ["OPENAI_API_KEY"] = saved


async def test_openhands_health_check_no_api_key() -> None:
    """check_health still returns True without API key (local LLM supported)."""
    saved = os.environ.pop("OPENAI_API_KEY", None)
    try:
        agent = runners.OpenHandsAgent(api_key="")
        # API key is not required when using a local LLM
        assert await agent.check_health() == runners._SDK_AVAILABLE
    finally:
        if saved is not None:
            os.environ["OPENAI_API_KEY"] = saved


@pytest.mark.asyncio
@pytest.mark.skipif("not runners._SDK_AVAILABLE", reason="OpenHands SDK is required")
async def test_execute_cancellation_joins_local_conversation_before_process_owner_releases(
    tmp_path: Path,
) -> None:
    started = threading.Event()
    paused = threading.Event()
    allow_exit = threading.Event()
    marker = tmp_path / "conversation-writes.txt"

    class ControlledConversation:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def send_message(self, _message: str) -> None:
            pass

        def pause(self) -> None:
            paused.set()

        def run(self) -> None:
            marker.write_text("running\n")
            started.set()
            paused.wait(timeout=5)
            allow_exit.wait(timeout=5)
            with marker.open("a", encoding="utf-8") as stream:
                stream.write("finished\n")

    agent = runners.OpenHandsAgent(
        api_key="test-key",
        tools=[],
        conversation_factory=ControlledConversation,
    )
    cancellation = ExecutionCancellation(runner_cancel=agent.cancel)
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=2)
    registry.reserve("run-1", "exec-1", cancellation)
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        execution_id="exec-1",
        working_dir=str(tmp_path),
        prompt="test",
        requirements=["R1"],
    )
    owner = asyncio.create_task(agent.execute(context, _noop_update, _noop_submit))
    registry.register("exec-1", owner, cancellation)
    try:
        assert await asyncio.to_thread(started.wait, 5)
        quiescence = asyncio.create_task(registry.quiesce_run("run-1"))
        await asyncio.sleep(0.05)
        assert paused.is_set()
        assert not quiescence.done()
        assert registry.is_running("exec-1")
        allow_exit.set()
        await asyncio.wait_for(quiescence, timeout=5)
        assert owner.done()
        writes_at_release = marker.read_bytes()
        await asyncio.sleep(0.05)
        assert marker.read_bytes() == writes_at_release
        assert writes_at_release.endswith(b"finished\n")
    finally:
        allow_exit.set()
        if not owner.done():
            owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
