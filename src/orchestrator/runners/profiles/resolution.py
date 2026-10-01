"""Resolve stable Agent bindings and task-over-Agent cognitive profiles."""

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import ModelProfile
from orchestrator.runners.profiles.schemas import AgentSchema
from orchestrator.runners.profiles.service import get_agent


class ResolvedAgentBinding(BaseModel):
    model_config = ConfigDict(frozen=True)

    agent: AgentSchema
    effective_profile: ModelProfile


async def resolve_agent_binding(
    session: AsyncSession,
    agent_id: str,
    task_profile: ModelProfile | None = None,
) -> ResolvedAgentBinding:
    """Read by ID and apply task profile precedence; missing IDs fail explicitly."""
    agent = await get_agent(session, agent_id)
    return ResolvedAgentBinding(
        agent=agent,
        effective_profile=task_profile if task_profile is not None else agent.model_profile,
    )
