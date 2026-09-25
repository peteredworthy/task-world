"""Every registered graph runner must satisfy dispatch's owned-close contract."""

import pytest

from orchestrator.config import AgentRunnerType
from orchestrator.runners import (
    RunnerExecutionCloseCapability,
    RunnerExecutionClosure,
    create_agent_runner,
    get_graph_capable_agent_runner_types,
    is_graph_capable_configuration,
)

pytestmark = pytest.mark.graph_qualification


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
