"""Unit tests for DockerOpenHandsAgent.

These tests verify agent metadata, prompt construction, and platform detection
without requiring Docker, the SDK, or any network access.
"""

import pytest

from orchestrator import runners
from orchestrator.runners import (
    DOCKER_OPENHANDS_RECOVERY_TOOL_NAME,
    build_openhands_prompt,
)
from orchestrator.runners.errors import AgentNotAvailableError
from orchestrator.config import ChecklistStatus
from orchestrator.runners.types import ExecutionContext
from orchestrator.config import AgentRunnerType

# Reading an OpenHands name from runners loads the SDK, which takes over a second.
# Do it while a test runs, not on import, and keep those tests on one worker.
pytestmark = pytest.mark.xdist_group("openhands-sdk")


def test_docker_agent_info() -> None:
    agent = runners.DockerOpenHandsAgent()
    assert agent.info.agent_runner_type == AgentRunnerType.OPENHANDS_DOCKER
    assert agent.info.name == "OpenHands (Docker)"
    assert agent.info.runtime_observation.mode == "unsupported"
    assert "container" in agent.info.runtime_observation.reason


def test_docker_build_prompt_contains_requirements() -> None:
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Do the thing",
        requirements=["req-A", "req-B"],
    )
    prompt = build_openhands_prompt(context)

    assert "Do the thing" in prompt
    assert "req-A" in prompt
    assert "req-B" in prompt
    assert "Requirements" in prompt
    assert "update_checklist" in prompt
    assert "submit" in prompt


def test_docker_platform_detection() -> None:
    """_detect_platform returns a valid platform string or None."""
    result = runners._detect_platform()  # pyright: ignore[reportPrivateUsage]
    if result is not None:
        assert result.startswith("linux/")
        assert result in ("linux/amd64", "linux/arm64")


def test_docker_recovery_prompt_matches_registered_sdk_tool_name() -> None:
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Recover the task",
        requirements=["R1"],
    )

    tool_name = runners.docker_openhands_recovery_tool_name()
    prompt = runners.build_docker_openhands_prompt(
        context,
        is_verifier=False,
        recovery_available=True,
    )

    assert tool_name == DOCKER_OPENHANDS_RECOVERY_TOOL_NAME
    assert f"**{tool_name}**" in prompt
    assert "**orc_complete_recovery**" not in prompt
    if runners._SDK_AVAILABLE:
        assert tool_name == "docker_orc_complete_recovery"


def test_docker_prompt_rejects_graph_mcp_context() -> None:
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Do graph work",
        requirements=["R1"],
        graph_mcp_url="http://localhost:8000/mcp-graph/token/sse",
        available_tools=["request_clarification"],
    )

    with pytest.raises(ValueError, match="does not support graph MCP"):
        runners.build_docker_openhands_prompt(context)


async def test_docker_execute_rejects_graph_context_before_sdk_or_container() -> None:
    context = ExecutionContext(
        run_id="run-1",
        task_id="task-1",
        working_dir="/tmp/work",
        prompt="Do graph work",
        requirements=["R1"],
        graph_mcp_url="http://localhost:8000/mcp-graph/token/sse",
    )

    async def update(req_id: str, status: ChecklistStatus, note: str | None) -> None:
        return None

    async def submit() -> None:
        return None

    with pytest.raises(AgentNotAvailableError, match="does not support graph MCP"):
        await runners.DockerOpenHandsAgent().execute(context, update, submit)
