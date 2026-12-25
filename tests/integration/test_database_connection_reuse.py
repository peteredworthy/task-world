"""A file database keeps idle connections without holding locks or stale data."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.engine import AdaptedConnection, ExceptionContext
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.db import (
    EventV2Model,
    create_backup,
    create_engine,
    create_session_factory,
    init_db,
)

INSERT_EVENT = (
    "INSERT INTO events_v2 (aggregate_id, event_type, payload, timestamp, version) "
    "VALUES ('run', 'noted', '{}', '2026-01-01T00:00:00+00:00', ?)"
)


async def _append(sessions: async_sessionmaker[AsyncSession], version: int) -> None:
    async with sessions() as session:
        session.add(
            EventV2Model(
                aggregate_id="run",
                event_type="noted",
                payload=json.dumps({}),
                timestamp=datetime.now(timezone.utc).isoformat(),
                version=version,
            )
        )
        await session.commit()


async def _count(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        return int(await session.scalar(select(func.count()).select_from(EventV2Model)) or 0)


def _write_from_outside(path: Path, version: int) -> None:
    """Write as another process would: a separate connection that never waits."""
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        other.execute(INSERT_EVENT, (version,))
        other.execute("COMMIT")


def _checkpoint_from_outside(path: Path) -> tuple[int, int, int]:
    with closing(sqlite3.connect(path, timeout=0)) as other:
        return other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()


async def _open(path: Path) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_engine(path)
    await init_db(engine)
    return engine, create_session_factory(engine)


async def test_reused_connections_see_writes_from_another_connection(tmp_path: Path) -> None:
    path = tmp_path / "shared.db"
    engine, sessions = await _open(path)
    try:
        for version in range(1, 4):
            assert await _count(sessions) == version - 1
            _write_from_outside(path, version)
        assert await _count(sessions) == 3
    finally:
        await engine.dispose()


async def test_idle_connections_block_neither_writers_nor_checkpoints(tmp_path: Path) -> None:
    path = tmp_path / "idle.db"
    engine, sessions = await _open(path)
    try:
        await _append(sessions, 1)
        assert await asyncio.gather(*(_count(sessions) for _ in range(6))) == [1] * 6
        async with sessions() as abandoned:
            await abandoned.execute(text("BEGIN IMMEDIATE"))
            await abandoned.scalar(select(func.count()).select_from(EventV2Model))

        _write_from_outside(path, 2)
        busy, remaining, _ = _checkpoint_from_outside(path)
        assert (busy, remaining) == (0, 0)
    finally:
        await engine.dispose()


async def test_dispose_leaves_running_work_intact_and_the_engine_usable(tmp_path: Path) -> None:
    path = tmp_path / "disposed.db"
    engine, sessions = await _open(path)
    try:
        async with sessions() as running:
            await running.execute(text("BEGIN IMMEDIATE"))
            await engine.dispose()
            await running.execute(text(INSERT_EVENT.replace("?", "1")))
            await running.commit()
        assert await _count(sessions) == 1
        await _append(sessions, 2)
        assert await _count(sessions) == 2
    finally:
        await engine.dispose()


async def test_a_clean_shutdown_folds_everything_into_the_main_file(tmp_path: Path) -> None:
    path = tmp_path / "closed.db"
    engine, sessions = await _open(path)
    await _append(sessions, 1)
    await engine.dispose()
    assert not path.with_name("closed.db-wal").exists()


async def test_cancelled_statement_leaves_no_lock_or_snapshot_on_reuse(tmp_path: Path) -> None:
    """The caller may keep the cancellation, and with it the unfinished cursor."""
    path = tmp_path / "cancelled.db"
    engine = create_engine(path)
    loop = asyncio.get_running_loop()
    started, observed, release = asyncio.Event(), asyncio.Event(), Event()

    def hold() -> int:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return 1

    def register(connection: AdaptedConnection, _record: object) -> None:
        connection.run_async(lambda raw: raw.create_function("hold", 0, hold))

    def observe(context: ExceptionContext) -> None:
        if isinstance(context.original_exception, asyncio.CancelledError):
            observed.set()

    event.listen(engine.sync_engine, "connect", register)
    event.listen(engine.sync_engine, "handle_error", observe)
    await init_db(engine)
    sessions = create_session_factory(engine)
    await _append(sessions, 1)

    async def read() -> None:
        async with sessions() as session:
            await session.execute(text("BEGIN"))
            await session.stream(text("SELECT version + hold() FROM events_v2 UNION ALL SELECT 2"))

    task = asyncio.create_task(read())
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        await asyncio.wait_for(observed.wait(), 5)
        release.set()
        with pytest.raises(asyncio.CancelledError) as cancellation:
            await asyncio.wait_for(asyncio.shield(task), 5)

        # A connection still reading the old snapshot would miss this write and
        # then fail its own write with SQLITE_BUSY_SNAPSHOT.
        _write_from_outside(path, 2)
        for _ in range(5):
            assert await _count(sessions) == 2
        await _append(sessions, 3)
        assert cancellation.value is not None
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


def test_one_engine_serves_consecutive_event_loops(tmp_path: Path) -> None:
    path = tmp_path / "loops.db"
    engine = create_engine(path)
    sessions = create_session_factory(engine)

    async def first() -> None:
        await init_db(engine)
        await asyncio.gather(*(_count(sessions) for _ in range(6)))
        await _append(sessions, 1)

    async def second() -> int:
        await _append(sessions, 2)
        return await _count(sessions)

    asyncio.run(first())
    assert asyncio.run(second()) == 2
    asyncio.run(engine.dispose())


async def test_backup_of_an_open_database_contains_every_commit(tmp_path: Path) -> None:
    path = tmp_path / "live.db"
    engine, sessions = await _open(path)
    try:
        await _append(sessions, 1)
        path.chmod(0o600)
        metadata = await create_backup(path, tmp_path / "backups")
        await _append(sessions, 2)
    finally:
        await engine.dispose()

    with closing(sqlite3.connect(metadata.db_path)) as backup:
        assert backup.execute("SELECT version FROM events_v2").fetchall() == [(1,)]
    assert Path(metadata.db_path).stat().st_mode & 0o777 == 0o600
