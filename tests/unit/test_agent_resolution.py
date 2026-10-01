"""Unit tests for agent ID resolution and system prompt lookup."""

from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from orchestrator.config import ModelProfile, resolve_agent_id
from orchestrator.runners import AgentConfigModel, AgentNotFoundError, resolve_agent_binding
from orchestrator.db import Base


# ---------------------------------------------------------------------------
# resolve_agent_id — pure function, no DB needed
# ---------------------------------------------------------------------------


class TestResolveAgentId:
    def test_planner_default_has_stable_identity(self) -> None:
        assert resolve_agent_id("planner") == "default-planner"

    def test_task_agent_wins_over_all(self) -> None:
        assert resolve_agent_id("builder", "TaskAgent", "StepAgent", "RoutineAgent") == "TaskAgent"

    def test_step_agent_wins_over_routine_and_default(self) -> None:
        assert resolve_agent_id("builder", None, "StepAgent", "RoutineAgent") == "StepAgent"

    def test_routine_agent_wins_over_default(self) -> None:
        assert resolve_agent_id("builder", None, None, "RoutineAgent") == "RoutineAgent"

    def test_system_default_builder_when_all_none(self) -> None:
        assert resolve_agent_id("builder", None, None, None) == "default-builder"

    def test_system_default_verifier_when_all_none(self) -> None:
        assert resolve_agent_id("verifier", None, None, None) == "default-verifier"

    def test_task_none_step_none_routine_set(self) -> None:
        assert resolve_agent_id("verifier", None, None, "CustomVerifier") == "CustomVerifier"

    def test_task_overrides_step(self) -> None:
        assert resolve_agent_id("verifier", "TaskV", "StepV", None) == "TaskV"

    def test_task_overrides_routine(self) -> None:
        assert resolve_agent_id("verifier", "TaskV", None, "RoutineV") == "TaskV"


# ---------------------------------------------------------------------------
# resolve_agent_binding — requires DB
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session(tmp_path) -> AsyncGenerator[AsyncSession, None]:
    db_path = tmp_path / "test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async_session = async_sessionmaker(engine, expire_on_commit=False)
    async with async_session() as s:
        yield s
    await engine.dispose()


class TestGetAgentSystemPrompt:
    @pytest.mark.parametrize("task_profile", [None, *ModelProfile])
    async def test_task_profile_precedes_bound_agent_profile(
        self, session: AsyncSession, task_profile: ModelProfile | None
    ) -> None:
        from datetime import UTC, datetime

        session.add(
            AgentConfigModel(
                id="stable-designer",
                name="Editable display name",
                system_prompt="Keep this prompt.",
                default_prompt="",
                model_profile="designer",
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        await session.commit()
        resolved = await resolve_agent_binding(session, "stable-designer", task_profile)
        assert resolved.effective_profile == (task_profile or ModelProfile.DESIGNER)
        assert resolved.agent.system_prompt == "Keep this prompt."
        assert resolved.agent.name == "Editable display name"
        with pytest.raises(AgentNotFoundError):
            await resolve_agent_binding(session, "Editable display name", task_profile)

    async def test_returns_system_prompt_for_existing_agent(self, session: AsyncSession) -> None:
        from datetime import datetime, timezone

        import uuid

        model = AgentConfigModel(
            id=str(uuid.uuid4()),
            name="TestBuilder",
            system_prompt="You are a skilled builder.",
            default_prompt="You are a skilled builder.",
            model_profile="coder",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(model)
        await session.commit()

        result = await resolve_agent_binding(session, model.id)
        assert result.agent.system_prompt == "You are a skilled builder."

    async def test_missing_agent_id_raises(self, session: AsyncSession) -> None:
        with pytest.raises(AgentNotFoundError, match="NonExistentAgent"):
            await resolve_agent_binding(session, "NonExistentAgent")

    async def test_missing_default_agent_id_raises(self, session: AsyncSession) -> None:
        with pytest.raises(AgentNotFoundError, match="default-builder"):
            await resolve_agent_binding(session, "default-builder")

    async def test_returns_correct_agent_among_multiple(self, session: AsyncSession) -> None:
        from datetime import datetime, timezone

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
