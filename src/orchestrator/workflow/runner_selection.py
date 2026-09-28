"""Shared runner selection admission for run start and resume."""

from orchestrator.config import AgentRunnerType
from orchestrator.workflow.errors import InvalidTransitionError, RetiredAgentRunnerError


def ensure_executable_agent_runner(
    current_agent_runner_type: AgentRunnerType | None,
    replacement_agent_runner_type: AgentRunnerType | None = None,
) -> None:
    """Reject retired execution unless an active replacement is explicit."""
    if current_agent_runner_type is None and replacement_agent_runner_type is None:
        raise InvalidTransitionError("no selected runner", "start or resume")
    if replacement_agent_runner_type == AgentRunnerType.RETIRED:
        raise RetiredAgentRunnerError(replacement_agent_runner_type.value)
    if (
        current_agent_runner_type == AgentRunnerType.RETIRED
        and replacement_agent_runner_type is None
    ):
        raise RetiredAgentRunnerError(current_agent_runner_type.value)
