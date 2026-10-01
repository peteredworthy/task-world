"""Integration tests for resolve_agent_binding — requires DB."""

import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from orchestrator.runners import AgentConfigModel, AgentNotFoundError, resolve_agent_binding
from orchestrator.db import Base


@pytest_asyncio.fixture(scope="module")
async def session(tmp_path_factory) -> AsyncGenerator[AsyncSession, None]:
    db_path = tmp_path_factory.mktemp("agent_resolution") / "test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async_session = async_sessionmaker(engine, expire_on_commit=False)
    async with async_session() as s:
        yield s
    await engine.dispose()


class TestGetAgentSystemPrompt:
    async def test_returns_system_prompt_for_existing_agent(self, session: AsyncSession) -> None:
        now = datetime.now(timezone.utc)
        model = AgentConfigModel(
            id=str(uuid.uuid4()),
            name="TestBuilder",
            system_prompt="You are a skilled builder.",
            default_prompt="You are a skilled builder.",
            model_profile="coder",
            created_at=now,
            updated_at=now,
        )
        session.add(model)
        await session.commit()

        result = await resolve_agent_binding(session, model.id)
        assert result.agent.system_prompt == "You are a skilled builder."

    async def test_missing_agent_id_raises(self, session: AsyncSession) -> None:
        with pytest.raises(AgentNotFoundError, match="NonExistentAgent"):
            await resolve_agent_binding(session, "NonExistentAgent")

    async def test_unseeded_agent_id_raises(self, session: AsyncSession) -> None:
        # Uses a fresh name that was never inserted
        with pytest.raises(AgentNotFoundError, match="NeverInserted"):
            await resolve_agent_binding(session, "NeverInserted")

    async def test_returns_correct_agent_among_multiple(self, session: AsyncSession) -> None:
        now = datetime.now(timezone.utc)
        for name, prompt in [("Alpha", "Alpha prompt"), ("Beta", "Beta prompt")]:
            session.add(
                AgentConfigModel(
                    id=f"agent-{name.lower()}",
                    name=name,
                    system_prompt=prompt,
                    default_prompt=prompt,
                    model_profile="coder",
                    created_at=now,
                    updated_at=now,
                )
            )
        await session.commit()

        assert (
            await resolve_agent_binding(session, "agent-alpha")
        ).agent.system_prompt == "Alpha prompt"
        assert (
            await resolve_agent_binding(session, "agent-beta")
        ).agent.system_prompt == "Beta prompt"
