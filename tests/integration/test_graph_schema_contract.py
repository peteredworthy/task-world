"""A fresh graph-only schema excludes obsolete execution tables."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from orchestrator.db import create_engine, init_db


@pytest.mark.asyncio
async def test_fresh_database_has_no_retired_run_tables(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    engine = create_engine(path)
    await init_db(engine)
    await engine.dispose()
    with closing(sqlite3.connect(path)) as connection:
        tables = {
            name
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert "cost_records" not in tables
    assert "interaction_log_artifacts" not in tables
    assert "steps" not in tables
    assert "tasks" not in tables
    assert "attempts" not in tables
    assert "clarification_requests" not in tables
    assert "clarification_responses" not in tables
