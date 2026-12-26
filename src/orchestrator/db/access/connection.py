"""Database connection management."""

import asyncio
import logging
import threading
from pathlib import Path
from types import TracebackType
from typing import Any

from sqlalchemy import event, inspect, select, text
from sqlalchemy.engine import Connection, ExceptionContext
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry, StaticPool

from orchestrator.db.access.concurrency import RetryWithBackoff
from orchestrator.db.access.sqlite_driver import COMPILED_STATEMENTS
from orchestrator.db.orm.base import Base

logger = logging.getLogger(__name__)


def create_engine(db_path: Path | str = ":memory:") -> AsyncEngine:
    """Create an async SQLAlchemy engine.

    Args:
        db_path: Path to the SQLite database file. Use ":memory:" for in-memory.
    """
    db_path_str = str(db_path)
    if db_path_str == ":memory:":
        # StaticPool ensures all connections share the same in-memory database
        return create_async_engine(
            "sqlite+orchestrator://",
            echo=False,
            execution_options={"compiled_cache": COMPILED_STATEMENTS},
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

    # Sessions are short and frequent. Opening a connection starts a thread and
    # reads the whole schema, and closing the last one checkpoints and deletes
    # the WAL, so keep a few idle connections. They hold no transaction and no
    # read snapshot, so they never block a writer or hide another process's
    # commit. Checkouts are never refused: extra connections close on return.
    engine = create_async_engine(
        f"sqlite+orchestrator:///{db_path_str}",
        echo=False,
        execution_options={"compiled_cache": COMPILED_STATEMENTS},
        poolclass=AsyncAdaptedQueuePool,
        pool_size=_SQLITE_IDLE_CONNECTIONS,
        max_overflow=-1,
        pool_use_lifo=True,
    )
    _harden_sqlite_connection(engine)
    return engine


# Write concurrency mitigations for the file-backed engine. Multiple writers —
# the graph drive loop, agent REST callbacks, heartbeat renewals — contend on
# one database file. Without these, a concurrent writer raises
# ``sqlite3.OperationalError: database is locked`` immediately, which (see the
# db-locked driver-crash incident) killed the drive loop.
#   * WAL journal mode lets readers run concurrently with a writer and reduces
#     writer-vs-writer contention.
#   * busy_timeout makes a blocked writer wait (retrying internally) up to the
#     timeout for the lock instead of failing instantly.
_SQLITE_BUSY_TIMEOUT_MS = 5000
_SQLITE_IDLE_CONNECTIONS = 4
_CANCELLED_STATEMENT = "cancelled_statement"


def _harden_sqlite_connection(engine: AsyncEngine) -> None:
    """Configure SQLite concurrency and preserve rollback ownership on cancellation."""

    wal_lock = threading.Lock()
    wal_initialized = False

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(  # pyright: ignore[reportUnusedFunction]
        dbapi_connection: Any, _record: object
    ) -> None:
        nonlocal wal_initialized
        cursor = dbapi_connection.cursor()
        try:
            # WAL mode is persistent database state. Reissuing the mode-changing
            # pragma on every new connection takes the SQLite schema lock
            # and dominates short graph command transactions. Establish it once
            # per injected engine, while retaining the per-connection busy
            # timeout required for writer contention.
            with wal_lock:
                if not wal_initialized:
                    cursor.execute("PRAGMA journal_mode=WAL")
                    wal_initialized = True
            cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        finally:
            cursor.close()

    def keep_transaction_for_rollback(context: ExceptionContext) -> None:
        connection = context.connection
        if (
            isinstance(context.original_exception, asyncio.CancelledError)
            and context.statement is not None
            and connection is not None
            and not connection.invalidated
            and connection.in_transaction()
        ):
            # aiosqlite still owns the queued SQLite operation. Keep its
            # connection attached so session cleanup can roll back after the
            # statement. Invalidation can leave a live cursor holding the lock.
            context.is_disconnect = False
            connection.info[_CANCELLED_STATEMENT] = True

    def discard_after_cancellation(_connection: object, record: ConnectionPoolEntry) -> None:
        # An unfinished streaming cursor lives as long as the cancelled task's exception.
        # Until then its connection stays on an old snapshot: it would read
        # stale rows and fail its next write with SQLITE_BUSY_SNAPSHOT.
        if record.info.get(_CANCELLED_STATEMENT):
            record.invalidate()

    event.listen(engine.sync_engine, "handle_error", keep_transaction_for_rollback)
    event.listen(engine.sync_engine, "checkin", discard_after_cancellation)


class _ResilientAsyncSession(AsyncSession):
    """Join session cleanup before propagating cancellation."""

    async def __aexit__(
        self,
        type_: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        # SQLAlchemy shields close() from cancellation but lets the session
        # owner leave immediately if cancellation arrives during that shield.
        # A pending rollback can still own SQLite's writer at that point. Join
        # it before handing ownership back, then preserve cancellation.
        close_task = asyncio.create_task(self.close())
        interrupted = False
        while not close_task.done():
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                interrupted = True
        close_task.result()
        if interrupted:
            raise asyncio.CancelledError

    async def close(self) -> None:
        try:
            await super().close()
        except (OperationalError, asyncio.CancelledError):
            logger.debug("Suppressed error during session close (connection gone or cancelled)")


class DecodedRowCache:
    """Remember what the latest stored content of a few rows decoded to.

    Callers still read the row every time. An entry answers only for the exact
    content it was decoded from, so another writer's change is never hidden.
    Only immutable decoded values belong here.
    """

    def __init__(self, limit: int = 8) -> None:
        self._limit = limit
        self._entries: dict[object, tuple[object, object]] = {}

    def get(self, key: object, stored: object) -> object | None:
        entry = self._entries.get(key)
        return entry[1] if entry is not None and entry[0] == stored else None

    def put(self, key: object, stored: object, decoded: object) -> None:
        self._entries.pop(key, None)
        self._entries[key] = (stored, decoded)
        if len(self._entries) > self._limit:
            del self._entries[next(iter(self._entries))]


def create_session_factory(
    engine: AsyncEngine, *, write_retry: RetryWithBackoff | None = None
) -> async_sessionmaker[AsyncSession]:
    """Create a session factory bound to the given engine.

    Its sessions share one ``DecodedRowCache`` through ``session.info``, and the
    event stores wired to them share ``write_retry``.
    """
    return async_sessionmaker(
        engine,
        expire_on_commit=False,
        class_=_ResilientAsyncSession,
        info={
            DecodedRowCache: DecodedRowCache(),
            RetryWithBackoff: write_retry,
        },
    )


async def init_db(engine: AsyncEngine | str) -> None:
    """Create a fresh graph-only database or validate the supported format.

    Accepts either an ``AsyncEngine`` or a SQLite database path string. When a
    string is passed a temporary engine is created and disposed after use.

    The application has no schema-upgrade contract. Both file-backed and
    in-memory databases are initialized directly from the current ORM
    metadata; existing tables are left untouched and are never rewritten or
    deleted implicitly.
    """
    if isinstance(engine, str):
        tmp_engine = create_engine(engine)
        try:
            await init_db(tmp_engine)
        finally:
            await tmp_engine.dispose()
        return

    from orchestrator.db.format import (
        DATABASE_FORMAT_VERSION,
        UnsupportedPersistenceFormatError,
        validate_materialized_run_metadata,
        validate_stored_event,
    )
    from orchestrator.db.orm.models import EventV2Model, RunModel
    from orchestrator.runners import AgentConfigModel

    # Agent configuration is owned by runners, but is part of every supported
    # database. Register its ORM table before inspecting or creating metadata,
    # including standalone db/CLI callers that have not loaded graph runtime.
    _ = AgentConfigModel.__table__

    async with engine.begin() as conn:
        version = (await conn.execute(text("PRAGMA user_version"))).scalar_one()
        tables = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
        if not tables and version == 0:
            await conn.run_sync(Base.metadata.create_all, checkfirst=False)
            await conn.execute(text("PRAGMA user_version=1"))
            return
        if version != DATABASE_FORMAT_VERSION:
            raise UnsupportedPersistenceFormatError(
                f"Unsupported database format {version}; expected {DATABASE_FORMAT_VERSION}. "
                "Back up and reset disposable history, or recover a supported graph-only backup."
            )

        def validate_schema(sync: Connection) -> None:
            inspector = inspect(sync)
            expected = set(Base.metadata.tables)
            if set(tables) != expected:
                raise UnsupportedPersistenceFormatError(
                    "Unsupported database format: table set differs from current schema"
                )
            for name, table in Base.metadata.tables.items():
                actual = {column["name"] for column in inspector.get_columns(name)}
                if actual != set(table.columns.keys()):
                    raise UnsupportedPersistenceFormatError(
                        f"Unsupported database format: columns differ for {name}"
                    )

        await conn.run_sync(validate_schema)
        result = await conn.stream(
            select(
                EventV2Model.aggregate_id,
                EventV2Model.event_type,
                EventV2Model.payload,
                EventV2Model.timestamp,
            ).execution_options(yield_per=64)
        )
        try:
            async for row in result:
                validate_stored_event(
                    aggregate_id=row.aggregate_id,
                    event_type=row.event_type,
                    payload=row.payload,
                    timestamp=row.timestamp,
                )
        finally:
            await result.close()

        metadata = await conn.stream(
            select(
                RunModel.id,
                RunModel.status,
                RunModel.routine_embedded,
                RunModel.routine_source,
                RunModel.runner_type,
                RunModel.merge_strategy,
                RunModel.env_file_specs,
                RunModel.token_usage_by_model,
                RunModel.config,
                RunModel.created_at,
                RunModel.updated_at,
                RunModel.started_at,
                RunModel.completed_at,
                RunModel.runner_started_at.label("agent_runner_started_at"),
            ).execution_options(yield_per=64)
        )
        try:
            async for row in metadata.mappings():
                validate_materialized_run_metadata({str(key): value for key, value in row.items()})
        finally:
            await metadata.close()
