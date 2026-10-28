"""Integration tests for agent log capture and storage."""

import json
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import RoutineSource, RunStatus
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.db import RunRepository
from orchestrator.db import SqliteEventStore
from orchestrator.db import StoredEvent
from tests.run_metadata_fixtures import persist_run_fixture
from orchestrator.state.models import (
    Run,
)
from orchestrator.workflow import AgentErrorEvent, AgentOutputEvent

FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.fixture
def repo(session: AsyncSession) -> RunRepository:
    return RunRepository(session)


@pytest.fixture
def event_store(session: AsyncSession) -> SqliteEventStore:
    return SqliteEventStore(session)


def _payload(event: StoredEvent) -> dict[str, Any]:
    payload = json.loads(event.payload)
    assert isinstance(payload, dict)
    return payload


def _make_run_with_attempt() -> Run:
    """Create a graph run carrier for event-storage coverage."""
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    return Run(
        id="run-log-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        routine_id="simple-routine",
        routine_source=RoutineSource.LOCAL,
        created_at=now,
        updated_at=now,
        started_at=now,
    )


async def test_agent_output_event_stored(
    event_store: SqliteEventStore, session: AsyncSession
) -> None:
    """AgentOutputEvent can be stored and retrieved via events_v2."""
    # First create a run so the FK constraint is satisfied
    repo = RunRepository(session)
    run = _make_run_with_attempt()
    await persist_run_fixture(repo.session, run)
    await session.flush()

    event = AgentOutputEvent(
        timestamp=datetime(2025, 1, 15, 10, 31, 0, tzinfo=timezone.utc),
        run_id="run-log-1",
        event_type="agent_output",
        task_id="task-1",
        attempt_num=1,
        lines=["building feature...", "running tests..."],
        line_offset=0,
    )
    await event_store.append(event)
    await session.commit()

    events = await event_store.get_stream("run-log-1")
    assert events.pop(0).event_type == "run_created"
    assert len(events) == 1
    assert events[0].event_type == "agent_output"
    payload = _payload(events[0])
    assert payload["lines"] == ["building feature...", "running tests..."]
    assert payload["line_offset"] == 0


async def test_agent_error_event_stored(
    event_store: SqliteEventStore, session: AsyncSession
) -> None:
    """AgentErrorEvent can be stored and retrieved via events_v2."""
    repo = RunRepository(session)
    run = _make_run_with_attempt()
    await persist_run_fixture(repo.session, run)
    await session.flush()

    event = AgentErrorEvent(
        timestamp=datetime(2025, 1, 15, 10, 31, 0, tzinfo=timezone.utc),
        run_id="run-log-1",
        event_type="agent_error",
        task_id="task-1",
        attempt_num=1,
        error_type="AgentExecutionError",
        error_message="Agent stuck after 3 nudges, killed",
    )
    await event_store.append(event)
    await session.commit()

    events = await event_store.get_stream("run-log-1")
    assert events.pop(0).event_type == "run_created"
    assert len(events) == 1
    assert events[0].event_type == "agent_error"
    payload = _payload(events[0])
    assert payload["error_type"] == "AgentExecutionError"
    assert payload["error_message"] == "Agent stuck after 3 nudges, killed"
