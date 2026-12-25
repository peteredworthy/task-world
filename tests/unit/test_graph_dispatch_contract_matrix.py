"""Every registered graph runner must satisfy dispatch's owned-close contract."""

import pytest

from orchestrator.config import AgentRunnerType
from orchestrator.graph_runtime import SelectedRunnerGraphToolCatalog
from orchestrator.runners import (
    ExecutionContext,
    RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
    ReliablePlanToolPreflightError,
    RunnerExecutionCloseCapability,
    RunnerExecutionClosure,
    create_agent_runner,
    get_graph_capable_agent_runner_types,
    is_graph_capable_configuration,
)

pytestmark = pytest.mark.graph_qualification


@pytest.mark.xdist_group("openhands-sdk")
def test_every_graph_capable_runner_declares_owned_execution_and_close() -> None:
    supported = get_graph_capable_agent_runner_types()
    assert supported
    for runner_type in sorted(supported, key=lambda value: value.value):
        config: dict[str, str] = (
            {"command": "claude"} if runner_type == AgentRunnerType.CLI_SUBPROCESS else {}
        )
        assert is_graph_capable_configuration(runner_type, config)
        runner = create_agent_runner(runner_type, config, run_id="contract-check")
        assert isinstance(runner, RunnerExecutionClosure), runner_type
        close = runner.execution_close_capability
        assert isinstance(close, RunnerExecutionCloseCapability), runner_type
        assert close.supported, runner_type


def test_unowned_docker_runner_is_not_advertised_for_graph_dispatch() -> None:
    assert AgentRunnerType.OPENHANDS_DOCKER not in get_graph_capable_agent_runner_types()


def test_cli_and_codex_host_process_runners_are_advertised_for_graph_dispatch() -> None:
    supported = get_graph_capable_agent_runner_types()
    assert AgentRunnerType.CLI_SUBPROCESS in supported
    assert AgentRunnerType.CODEX_SERVER in supported


def test_codex_cli_admits_reliable_plan_with_the_execution_mcp_registry() -> None:
    config = {"command": "/opt/homebrew/bin/codex"}
    runner_type = AgentRunnerType.CLI_SUBPROCESS
    assert is_graph_capable_configuration(runner_type, config)
    context = ExecutionContext(
        run_id="run-codex-cli",
        task_id="planner",
        working_dir="/tmp",
        prompt="Construct the reliable plan",
        requirements=["R1"],
        available_tools=list(RELIABLE_PLAN_REQUIRED_TOOL_NAMES),
        required_tools=RELIABLE_PLAN_REQUIRED_TOOL_NAMES,
    )
    catalog = SelectedRunnerGraphToolCatalog(runner_type, config)
    catalog.preflight(context, graph_mcp_available=True)
    with pytest.raises(ReliablePlanToolPreflightError, match="graph MCP registry is unavailable"):
        catalog.preflight(context, graph_mcp_available=False)
