"""Integration tests for SqliteEventStore and PersistentEventEmitter."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import (
    SqliteEventStore,
    StoredEvent,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.workflow import (
    AgentErrorEvent,
    AgentOutputEvent,
    RunWorktreeCreationFailed,
    RunWorktreeUpdated,
    PersistentEventEmitter,
    WorkflowEvent,
)

NOW = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.fixture
def store(session: AsyncSession) -> SqliteEventStore:
    return SqliteEventStore(session)


def _payload(event: StoredEvent) -> dict[str, Any]:
    payload = json.loads(event.payload)
    assert isinstance(payload, dict)
    return payload


def _run_event(run_id: str = "run-1") -> RunWorktreeUpdated:
    return RunWorktreeUpdated(timestamp=NOW, run_id=run_id, worktree_path="/tmp/worktree")


def _output_event(
    run_id: str = "run-1", task_id: str = "task-1", line: str = "building"
) -> AgentOutputEvent:
    return AgentOutputEvent(timestamp=NOW, run_id=run_id, task_id=task_id, lines=[line])


async def test_append_and_retrieve(store: SqliteEventStore) -> None:
    await store.append(_run_event())

    events = await store.get_stream("run-1")
    assert len(events) == 1
    assert events[0].event_type == "run_worktree_updated"
    payload = _payload(events[0])
    assert payload["run_id"] == "run-1"
    assert payload["worktree_path"] == "/tmp/worktree"


async def test_order_preserved(store: SqliteEventStore) -> None:
    await store.append([_run_event(), _output_event(), _output_event(line="verifying")])
    loaded = await store.get_stream("run-1")
    assert [event.event_type for event in loaded] == [
        "run_worktree_updated",
        "agent_output",
        "agent_output",
    ]
    assert _payload(loaded[1])["lines"] == ["building"]
    assert _payload(loaded[2])["lines"] == ["verifying"]


async def test_filter_by_run_id(store: SqliteEventStore) -> None:
    await store.append([_run_event("run-a"), _run_event("run-b")])

    a_events = await store.get_stream("run-a")
    b_events = await store.get_stream("run-b")
    assert len(a_events) == 1
    assert len(b_events) == 1
    assert _payload(a_events[0])["run_id"] == "run-a"
    assert _payload(b_events[0])["run_id"] == "run-b"


async def test_metadata_and_output_event_types_serialize(store: SqliteEventStore) -> None:
    events: list[WorkflowEvent] = [
        _run_event(),
        _output_event("run-1", "t1"),
        RunWorktreeCreationFailed(timestamp=NOW, run_id="run-1", error="missing repo"),
        AgentErrorEvent(timestamp=NOW, run_id="run-1", task_id="t1", error_message="runner error"),
    ]
    await store.append(events)
    loaded = await store.get_stream("run-1")
    assert [event.event_type for event in loaded] == [
        "run_worktree_updated",
        "agent_output",
        "run_worktree_creation_failed",
        "agent_error",
    ]
    assert _payload(loaded[2])["error"] == "missing repo"
    assert _payload(loaded[3])["error_message"] == "runner error"


async def test_batch_persist(store: SqliteEventStore) -> None:
    await store.append([_run_event(), _output_event("run-1", "t1")])

    loaded = await store.get_stream("run-1")
    assert len(loaded) == 2


async def test_persistent_emitter(store: SqliteEventStore) -> None:
    emitter = PersistentEventEmitter(store)

    await emitter.emit(_run_event())

    loaded = await store.get_stream("run-1")
    assert len(loaded) == 1


async def test_persistent_emitter_batch(store: SqliteEventStore) -> None:
    emitter = PersistentEventEmitter(store)

    await emitter.emit_batch([_run_event(), _output_event("run-1", "t1")])

    loaded = await store.get_stream("run-1")
    assert len(loaded) == 2


async def test_persistent_emitter_listeners(store: SqliteEventStore) -> None:
    emitter = PersistentEventEmitter(store)
    received: list[WorkflowEvent] = []
    emitter.add_listener(received.append)

    event = _run_event()
    await emitter.emit(event)

    loaded = await store.get_stream("run-1")
    assert len(loaded) == 1
    assert received == [event]


async def test_persistent_emitter_batch_notifies_listeners(store: SqliteEventStore) -> None:
    emitter = PersistentEventEmitter(store)
    received: list[WorkflowEvent] = []
    emitter.add_listener(received.append)

    events: list[WorkflowEvent] = [_run_event(), _output_event("run-1", "t1")]
    await emitter.emit_batch(events)

    loaded = await store.get_stream("run-1")
    assert len(loaded) == 2
    assert received == events


async def test_empty_batch(store: SqliteEventStore) -> None:
    emitter = PersistentEventEmitter(store)
    await emitter.emit_batch([])
    loaded = await store.get_stream("run-1")
    assert loaded == []


async def test_empty_run_returns_empty_list(store: SqliteEventStore) -> None:
    events = await store.get_stream("run-1")
    assert events == []


async def test_event_payload_roundtrips(store: SqliteEventStore) -> None:
    await store.append(
        [
            AgentOutputEvent(
                timestamp=NOW, run_id="run-1", task_id="task-1", lines=["first", "second"]
            ),
            AgentErrorEvent(
                timestamp=NOW, run_id="run-1", task_id="task-1", error_message="runner stopped"
            ),
        ]
    )
    events = await store.get_stream("run-1")
    assert len(events) == 2
    assert _payload(events[0])["lines"] == ["first", "second"]
    assert _payload(events[0])["task_id"] == "task-1"
    assert _payload(events[1])["error_message"] == "runner stopped"
