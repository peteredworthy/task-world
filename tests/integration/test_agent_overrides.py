"""Agent model profile persistence through the public agents API."""

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app
from orchestrator.db import init_db


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = create_app(db_path=":memory:", routine_dirs=[])
    await init_db(app.state.engine)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            yield api
    finally:
        await app.state.engine.dispose()


async def test_model_profiles_roundtrip_per_agent(client: AsyncClient) -> None:
    """Each agent's model profile survives a POST and GET round trip."""
    profiles = (
        ("Integration-ArchAgent", "architect"),
        ("Integration-DesignAgent", "designer"),
        ("Integration-CodeAgent", "coder"),
        ("Integration-SummAgent", "summarizer"),
    )
    for name, profile in profiles:
        created = await client.post(
            "/api/agents",
            json={"name": name, "system_prompt": f"{name} prompt", "model_profile": profile},
        )
        assert created.status_code == 201, created.text
        assert created.json()["model_profile"] == profile
        fetched = await client.get(f"/api/agents/{created.json()['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["model_profile"] == profile
