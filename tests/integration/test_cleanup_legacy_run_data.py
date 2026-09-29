"""The one-time data cleanup keeps graph history and git state untouched."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from orchestrator.db import create_engine, init_db
from scripts.cleanup_legacy_run_data import cleanup, inventory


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


@pytest.fixture
async def disposable_db(tmp_path: Path) -> Path:
    path = tmp_path / "cleanup.db"
    engine = create_engine(path)
    await init_db(engine)
    await engine.dispose()
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            "CREATE TABLE steps (id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), "
            "config_id TEXT NOT NULL, title TEXT, order_index INTEGER, completed INTEGER, "
            "skipped INTEGER)"
        )
        connection.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, step_id TEXT NOT NULL "
            "REFERENCES steps(id), config_id TEXT NOT NULL, title TEXT, complexity TEXT, "
            "order_index INTEGER, status TEXT, checklist TEXT, current_attempt INTEGER, "
            "max_attempts INTEGER)"
        )
        connection.execute(
            "CREATE TABLE attempts (id TEXT PRIMARY KEY, task_id TEXT NOT NULL "
            "REFERENCES tasks(id), attempt_num INTEGER, duration_ms INTEGER, num_actions INTEGER)"
        )
        connection.execute(
            "CREATE TABLE cost_records (id TEXT PRIMARY KEY, run_id TEXT NOT NULL "
            "REFERENCES runs(id), task_id TEXT NOT NULL REFERENCES tasks(id))"
        )
        connection.execute(
            "CREATE TABLE interaction_log_artifacts (id TEXT PRIMARY KEY, "
            "run_id TEXT NOT NULL REFERENCES runs(id), "
            "cost_record_id TEXT REFERENCES cost_records(id))"
        )
        for run_id, mode in (("old", "legacy"), ("current", "graph")):
            connection.execute(
                "INSERT INTO runs (id, repo_name, status, execution_mode, oversight_state, "
                "runner_config, worktree_enabled, delete_worktree_on_completion, "
                "config, env_file_specs, current_step_index, created_at, updated_at, "
                "total_duration_ms, total_num_actions) VALUES "
                "(?, 'repo', 'completed', ?, '{}', '{}', 1, 0, '{}', '[]', 0, "
                "'2026-09-01', '2026-09-01', 0, 0)",
                (run_id, mode),
            )
            connection.execute(
                "INSERT INTO steps (id, run_id, config_id, title, order_index, completed, "
                "skipped) VALUES (?, ?, 'S-1', 'Step', 0, 0, 0)",
                (f"step-{run_id}", run_id),
            )
            connection.execute(
                "INSERT INTO tasks (id, step_id, config_id, title, complexity, order_index, "
                "status, checklist, current_attempt, max_attempts) "
                "VALUES (?, ?, 'T-1', 'Task', 'standard', 0, 'pending', '[]', 0, 3)",
                (f"task-{run_id}", f"step-{run_id}"),
            )
        connection.execute(
            "INSERT INTO attempts (id, task_id, attempt_num, duration_ms, num_actions) "
            "VALUES ('attempt-old', 'task-old', 1, 0, 0)"
        )
        connection.execute(
            "INSERT INTO cost_records (id, run_id, task_id) VALUES ('cost-old', 'old', 'task-old')"
        )
        connection.execute(
            "INSERT INTO interaction_log_artifacts (id, run_id, cost_record_id) "
            "VALUES ('interaction-old', 'old', 'cost-old')"
        )
        for position, aggregate_id in enumerate(("old", "graph:old", "graph:current"), 1):
            connection.execute(
                "INSERT INTO events_v2 "
                "(position, aggregate_id, event_type, payload, timestamp, version) "
                "VALUES (?, ?, 'test_event', '{}', '2026-09-01', 1)",
                (position, aggregate_id),
            )
        connection.commit()
    return path


def test_cleanup_removes_legacy_runs_and_graph_phantom_rows(disposable_db: Path) -> None:
    with closing(sqlite3.connect(disposable_db)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        before = inventory(connection)
        assert before["legacy_runs"] == 1
        assert before["graph_step_rows"] == 1
        assert before["graph_task_rows"] == 1
        assert before["legacy_cost_rows"] == 1
        assert before["legacy_interaction_rows"] == 1
        assert cleanup(connection) == before
        assert connection.execute("SELECT id FROM runs").fetchall() == [("current",)]
        assert not any(
            name in {"cost_records", "interaction_log_artifacts", "steps", "tasks", "attempts"}
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        )
        assert connection.execute(
            "SELECT aggregate_id FROM events_v2 ORDER BY position"
        ).fetchall() == [("graph:current",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cleanup_refuses_progressed_graph_task_without_deleting_rows(
    disposable_db: Path,
) -> None:
    with closing(sqlite3.connect(disposable_db)) as connection:
        connection.execute("UPDATE tasks SET status = 'building' WHERE id = 'task-current'")
        connection.commit()
        with pytest.raises(ValueError, match="unexpected retained data"):
            cleanup(connection)
        assert connection.execute("SELECT count(*) FROM runs").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM steps").fetchone()[0] == 2
