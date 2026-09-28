"""Integration coverage for shared graph and runner output batching."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.db import EventV2Model, create_engine, create_session_factory, init_db
from orchestrator.runners import OutputBatcher


class _FakeConnectionManager:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def broadcast_event(self, event: object) -> None:
        self.events.append(event)


class _CommitFailingSession(AsyncSession):
    async def commit(self) -> None:
        raise RuntimeError("commit failed")


@pytest.fixture
async def session_factory_fixture() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    yield factory
    await engine.dispose()


async def test_output_batching_timer_persists_single_line(
    session_factory_fixture: async_sessionmaker[AsyncSession],
) -> None:
    """A single quiet output line is persisted by the autonomous timer."""
    session_factory = session_factory_fixture
    manager = _FakeConnectionManager()
    batcher = OutputBatcher(
        session_factory=session_factory,
        flush_interval_ms=10,
        connection_manager=manager,
    )

    try:
        await batcher.add_line("timer-run", "timer-task", 1, "line a")
        await asyncio.sleep(0.05)

        async with session_factory() as session:
            result = await session.execute(
                select(EventV2Model)
                .where(EventV2Model.aggregate_id == "timer-run")
                .where(EventV2Model.event_type == "agent_output")
                .order_by(EventV2Model.position)
            )
            events = result.scalars().all()

        assert len(events) == 1
        payload = json.loads(events[0].payload)
        assert payload["task_id"] == "timer-task"
        assert payload["lines"] == ["line a"]
        assert payload["line_offset"] == 0
        assert len(manager.events) == 1
        assert manager.events[0].lines == ["line a"]
    finally:
        await batcher.aclose()


async def test_output_batching_session_factory_writes_jsonl_outbox(tmp_path: Path) -> None:
    """Session-factory flushes use the wired event store and write JSONL outbox rows."""
    db_path = tmp_path / "orchestrator.db"
    engine = create_engine(db_path)
    await init_db(engine)
    session_factory = create_session_factory(engine)

    try:
        batcher = OutputBatcher(session_factory=session_factory)
        await batcher.add_line("jsonl-run", "jsonl-task", 1, "line a")
        await batcher.add_line("jsonl-run", "jsonl-task", 1, "line b")
        await batcher.flush_immediate()
    finally:
        await engine.dispose()

    journal_path = tmp_path / ".orchestrator" / "state" / "history.jsonl"
    records = [json.loads(line) for line in journal_path.read_text().splitlines()]
    output_records = [record for record in records if record["event_type"] == "agent_output"]
    assert len(output_records) == 1
    payload = output_records[0]["payload"]
    assert payload["run_id"] == "jsonl-run"
    assert payload["task_id"] == "jsonl-task"
    assert payload["lines"] == ["line a", "line b"]
    assert payload["line_offset"] == 0


async def test_output_batching_commit_failure_does_not_write_jsonl_outbox(
    tmp_path: Path,
) -> None:
    """Outbox rows are written only after the events_v2 transaction commits."""
    db_path = tmp_path / "orchestrator.db"
    engine = create_engine(db_path)
    await init_db(engine)
    session_factory = async_sessionmaker(
        engine,
        expire_on_commit=False,
        class_=_CommitFailingSession,
    )

    try:
        batcher = OutputBatcher(session_factory=session_factory)
        await batcher.add_line("rollback-run", "rollback-task", 1, "line a")
        with pytest.raises(RuntimeError, match="commit failed"):
            await batcher.flush_immediate()
    finally:
        await engine.dispose()

    journal_path = tmp_path / ".orchestrator" / "state" / "history.jsonl"
    assert not journal_path.exists()
