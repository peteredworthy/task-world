"""URL wiring through injected real driver and SQLite collaborators.

TCP reachability, scope and durable acceptance are joined in the integration
runtime proof; these cases exercise production callback construction.
"""

from typing import Any

import pytest

from orchestrator.api import make_graph_runner
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.state import RunNotFoundError
from orchestrator.workflow import GraphRunDriver, WorkflowService


@pytest.mark.parametrize(
    "configured, expected",
    [("http://localhost:9999", "http://localhost:9999"), (None, "http://localhost:8000")],
)
async def test_graph_runner_constructs_real_driver_with_configured_url(
    configured: str | None, expected: str
) -> None:
    engine = create_engine(":memory:")
    await init_db(engine)
    sessions = create_session_factory(engine)

    async def create_service(session: Any) -> WorkflowService:
        return WorkflowService(session)

    observed: list[str] = []

    def create_driver(*args: Any, **kwargs: Any) -> GraphRunDriver:
        observed.append(kwargs["runtime_builder"].keywords["base_url"])
        return GraphRunDriver(*args, **kwargs)

    callback = make_graph_runner(
        sessions, create_service, base_url=configured, driver_factory=create_driver
    )
    try:
        with pytest.raises(RunNotFoundError):
            await callback("absent-disposable-run")
        assert observed == [expected]
    finally:
        await engine.dispose()
