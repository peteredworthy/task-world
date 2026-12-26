"""SQLAlchemy's aiosqlite dialect, registered as ``sqlite+orchestrator``, made cheaper.

aiosqlite hands every call to a thread that owns the connection. SQLAlchemy's
adapter makes four calls for one SELECT: open a cursor, execute, fetch, close.
Handing over costs more than most of our statements, so do all four at once.

Engines also share their compiled statements instead of compiling them again.
"""

import sqlite3
from collections import deque
from collections.abc import Callable
from typing import Any

import aiosqlite
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.sqlite.aiosqlite import (
    AsyncAdapt_aiosqlite_connection,
    AsyncAdapt_aiosqlite_cursor,
    AsyncAdapt_aiosqlite_dbapi,
    SQLiteDialect_aiosqlite,
)
from sqlalchemy.util import LRUCache

# Pass as the ``compiled_cache`` execution option of an engine.
COMPILED_STATEMENTS: LRUCache[Any, Any] = LRUCache(2000)


class _Cursor(AsyncAdapt_aiosqlite_cursor):
    __slots__ = ()

    def execute(self, operation: Any, parameters: Any = None) -> None:
        self._visit(lambda cursor: cursor.execute(operation, parameters or ()))

    def executemany(self, operation: Any, seq_of_parameters: Any) -> None:
        self._visit(lambda cursor: cursor.executemany(operation, seq_of_parameters))

    def _visit(self, run: Callable[[sqlite3.Cursor], object]) -> None:
        adapted: Any = self._adapt_connection
        connection: Any = self._connection

        def visit() -> None:
            cursor: sqlite3.Cursor = connection._conn.cursor()
            try:
                run(cursor)
                self.description = cursor.description
                if cursor.description:
                    self.lastrowid = self.rowcount = -1
                    self._rows = deque(cursor.fetchall())
                else:
                    self.lastrowid, self.rowcount = cursor.lastrowid, cursor.rowcount
            finally:
                cursor.close()

        try:
            self.await_(connection._execute(visit))
        except Exception as error:
            adapted._handle_exception(error)


class _Connection(AsyncAdapt_aiosqlite_connection):
    __slots__ = ()

    def cursor(self, server_side: bool = False) -> AsyncAdapt_aiosqlite_cursor:
        return super().cursor(server_side=True) if server_side else _Cursor(self)


class _Driver(AsyncAdapt_aiosqlite_dbapi):
    def connect(self, *arg: Any, **kw: Any) -> _Connection:
        adapted: Any = super().connect(*arg, **kw)
        return _Connection(self, adapted._connection)


class OrchestratorSQLiteDialect(SQLiteDialect_aiosqlite):
    """SQLite as every engine in this process speaks it.

    The cache key of a compiled statement contains the dialect. Instances never
    differ in anything that affects compilation, so they compare equal.
    """

    supports_statement_cache = True

    @classmethod
    def import_dbapi(cls) -> AsyncAdapt_aiosqlite_dbapi:
        return _Driver(aiosqlite, sqlite3)

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self)

    def __hash__(self) -> int:
        return hash(type(self))


registry.register("sqlite.orchestrator", __name__, OrchestratorSQLiteDialect.__name__)
