"""Prepared states that let a qualification test start just before its behaviour."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app, get_evaluation_clock
from orchestrator.config import GlobalConfig
from orchestrator.db import init_db
from orchestrator.graph_runtime import FrozenEvaluationBench, frozen_evaluation_bench
from tests.qualification_evidence import scripted_qualifier


def evaluation_bench(root: Path) -> AbstractAsyncContextManager[FrozenEvaluationBench]:
    """A running server ready for frozen evaluation cases.

    The five case repositories and the default agents exist, and preflight gets
    its decision-v1 qualification without executing the joined cases.
    """
    return frozen_evaluation_bench(root, qualifier=scripted_qualifier)


def copy_database(source: Path, target: Path) -> None:
    """Copy a SQLite database that may still be open."""
    with closing(sqlite3.connect(source)) as original, closing(sqlite3.connect(target)) as copy:
        original.backup(copy)


@asynccontextmanager
async def reopened(
    workspace: Path, database: Path, *, now: datetime
) -> AsyncGenerator[tuple[FastAPI, AsyncClient]]:
    """A new server over a copy of a bench's database, at this evaluation time."""
    copy_database(workspace / "probe.db", database)
    app = create_app(
        db_path=str(database),
        routine_dirs=[],
        global_config=GlobalConfig.model_validate(
            {
                "paths": {
                    "repos_dir": str(workspace / "repos"),
                    "worktrees_dir": str(workspace / "worktrees"),
                }
            }
        ),
    )
    app.dependency_overrides[get_evaluation_clock] = lambda: lambda: now
    await init_db(app.state.engine)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://reopened"
        ) as client:
            yield app, client
    finally:
        await app.state.engine.dispose()


@dataclass(frozen=True)
class RecordedCase:
    """A finished evaluation workspace whose first case has a passing verdict.

    The workspace is shared: change a copy of its database, never the original.
    """

    workspace: Path
    case: dict[str, Any]
    batch: dict[str, Any]
    next_run_id: str
    """The batch's second case, created but never started."""
    cancelled_beside: dict[str, Any]
    """The run of another batch, cancelled while this case was running."""
    cancelled_batch: dict[str, Any]

    def reopened(
        self, database: Path, *, now: datetime
    ) -> AbstractAsyncContextManager[tuple[FastAPI, AsyncClient]]:
        return reopened(self.workspace, database, now=now)
