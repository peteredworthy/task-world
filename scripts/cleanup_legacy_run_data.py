"""One-time removal of retired run records and obsolete step/task projections.

Usage: uv run python scripts/cleanup_legacy_run_data.py --db /absolute/path/orchestrator.db
Add --apply only after stopping the service. The default is a read-only dry run.
"""

from __future__ import annotations

import argparse
import json
import socket
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path


def _count(connection: sqlite3.Connection, sql: str) -> int:
    return int(connection.execute(sql).fetchone()[0])


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _count_if_present(connection: sqlite3.Connection, table: str, sql: str) -> int:
    return _count(connection, sql) if _table_exists(connection, table) else 0


def inventory(connection: sqlite3.Connection) -> dict[str, int]:
    """Count the rows that this cleanup would remove."""
    legacy_runs = "SELECT id FROM runs WHERE execution_mode = 'legacy'"
    graph_runs = "SELECT id FROM runs WHERE execution_mode = 'graph'"
    legacy_steps = f"SELECT id FROM steps WHERE run_id IN ({legacy_runs})"
    legacy_tasks = f"SELECT id FROM tasks WHERE step_id IN ({legacy_steps})"
    legacy_requests = f"SELECT id FROM clarification_requests WHERE run_id IN ({legacy_runs})"
    return {
        "legacy_runs": _count(connection, f"SELECT count(*) FROM runs WHERE id IN ({legacy_runs})"),
        "unsupported_mode_runs": _count(
            connection,
            "SELECT count(*) FROM runs WHERE execution_mode NOT IN ('legacy', 'graph')",
        ),
        "legacy_step_rows": _count_if_present(
            connection, "steps", f"SELECT count(*) FROM steps WHERE id IN ({legacy_steps})"
        ),
        "legacy_task_rows": _count_if_present(
            connection, "tasks", f"SELECT count(*) FROM tasks WHERE id IN ({legacy_tasks})"
        ),
        "legacy_attempt_rows": _count_if_present(
            connection,
            "attempts",
            f"SELECT count(*) FROM attempts WHERE task_id IN ({legacy_tasks})",
        ),
        "legacy_cost_rows": (
            _count(connection, f"SELECT count(*) FROM cost_records WHERE run_id IN ({legacy_runs})")
            if _table_exists(connection, "cost_records")
            else 0
        ),
        "legacy_interaction_rows": (
            _count(
                connection,
                f"SELECT count(*) FROM interaction_log_artifacts WHERE run_id IN ({legacy_runs})",
            )
            if _table_exists(connection, "interaction_log_artifacts")
            else 0
        ),
        "legacy_clarification_requests": _count(
            connection,
            f"SELECT count(*) FROM clarification_requests WHERE id IN ({legacy_requests})",
        ),
        "legacy_clarification_responses": _count(
            connection,
            f"SELECT count(*) FROM clarification_responses WHERE request_id IN ({legacy_requests})",
        ),
        "graph_step_rows": _count_if_present(
            connection, "steps", f"SELECT count(*) FROM steps WHERE run_id IN ({graph_runs})"
        ),
        "graph_task_rows": _count_if_present(
            connection,
            "tasks",
            f"SELECT count(*) FROM tasks WHERE step_id IN "
            f"(SELECT id FROM steps WHERE run_id IN ({graph_runs}))",
        ),
        "legacy_workflow_events": _count(
            connection,
            f"SELECT count(*) FROM events_v2 WHERE aggregate_id IN ({legacy_runs})",
        ),
        "legacy_graph_events": _count(
            connection,
            "SELECT count(*) FROM events_v2 WHERE aggregate_id IN "
            "(SELECT 'graph:' || id FROM runs WHERE execution_mode = 'legacy')",
        ),
        "graph_attempt_rows": _count_if_present(
            connection,
            "attempts",
            f"SELECT count(*) FROM attempts WHERE task_id IN "
            f"(SELECT tasks.id FROM tasks JOIN steps ON tasks.step_id = steps.id "
            f"WHERE steps.run_id IN ({graph_runs}))",
        ),
        "graph_cost_rows": (
            _count(connection, f"SELECT count(*) FROM cost_records WHERE run_id IN ({graph_runs})")
            if _table_exists(connection, "cost_records")
            else 0
        ),
        "graph_interaction_rows": (
            _count(
                connection,
                f"SELECT count(*) FROM interaction_log_artifacts WHERE run_id IN ({graph_runs})",
            )
            if _table_exists(connection, "interaction_log_artifacts")
            else 0
        ),
        "nonpending_graph_task_rows": _count_if_present(
            connection,
            "tasks",
            f"SELECT count(*) FROM tasks WHERE status != 'pending' AND step_id IN "
            f"(SELECT id FROM steps WHERE run_id IN ({graph_runs}))",
        ),
        "surviving_child_runs": _count(
            connection,
            f"SELECT count(*) FROM runs WHERE execution_mode != 'legacy' "
            f"AND parent_run_id IN ({legacy_runs})",
        ),
    }


def cleanup(connection: sqlite3.Connection) -> dict[str, int]:
    """Delete retired rows atomically, preserving all run git worktrees and branches."""
    before = inventory(connection)
    existing_violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    if existing_violations:
        raise ValueError(
            f"Cleanup refused: existing foreign key violations: {existing_violations[:5]}"
        )
    unsafe = (
        "unsupported_mode_runs",
        "graph_attempt_rows",
        "graph_cost_rows",
        "graph_interaction_rows",
        "nonpending_graph_task_rows",
        "surviving_child_runs",
    )
    if any(before[key] for key in unsafe):
        raise ValueError(f"Cleanup refused: unexpected retained data: {before}")

    legacy_runs = "SELECT id FROM runs WHERE execution_mode = 'legacy'"
    legacy_requests = f"SELECT id FROM clarification_requests WHERE run_id IN ({legacy_runs})"
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            f"DELETE FROM clarification_responses WHERE request_id IN ({legacy_requests})"
        )
        connection.execute(f"DELETE FROM clarification_requests WHERE run_id IN ({legacy_runs})")
        if _table_exists(connection, "interaction_log_artifacts"):
            connection.execute("DROP TABLE interaction_log_artifacts")
        if _table_exists(connection, "cost_records"):
            connection.execute("DROP TABLE cost_records")
        for table in ("attempts", "tasks", "steps"):
            if _table_exists(connection, table):
                connection.execute(f"DELETE FROM {table}")
                connection.execute(f"DROP TABLE {table}")
        for (table,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ):
            if table in {
                "runs",
                "steps",
                "tasks",
                "attempts",
                "cost_records",
                "interaction_log_artifacts",
                "clarification_requests",
                "clarification_responses",
                "events_v2",
            }:
                continue
            quoted_table = table.replace('"', '""')
            columns = {row[1] for row in connection.execute(f'PRAGMA table_info("{quoted_table}")')}
            if "run_id" in columns:
                connection.execute(f'DELETE FROM "{quoted_table}" WHERE run_id IN ({legacy_runs})')
        connection.execute(
            f"DELETE FROM events_v2 WHERE aggregate_id IN ({legacy_runs}) "
            f"OR aggregate_id IN (SELECT 'graph:' || id FROM runs "
            f"WHERE execution_mode = 'legacy')"
        )
        connection.execute("DELETE FROM runs WHERE execution_mode = 'legacy'")
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise ValueError(f"Cleanup refused: foreign key violations: {violations[:5]}")
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return before


def _service_is_listening() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=1):
            return True
    except OSError:
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="Absolute database path")
    parser.add_argument("--apply", action="store_true", help="Back up, then delete rows")
    args = parser.parse_args()
    path: Path = args.db
    if not path.is_absolute() or not path.is_file():
        parser.error("--db must name an existing absolute database file")
    if args.apply and _service_is_listening():
        parser.error("Stop the service on port 8000 before applying cleanup")

    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as source:
        before = inventory(source)
        print(json.dumps({"database": str(path), "dry_run": not args.apply, **before}))
        if not args.apply:
            return
        unsafe = (
            "unsupported_mode_runs",
            "graph_attempt_rows",
            "graph_cost_rows",
            "graph_interaction_rows",
            "nonpending_graph_task_rows",
            "surviving_child_runs",
        )
        if any(before[key] for key in unsafe):
            parser.error("Unexpected retained graph data; no changes made")
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.bak-{timestamp}")
        if backup.exists():
            parser.error(f"Backup already exists: {backup}")
        with closing(sqlite3.connect(backup)) as destination:
            source.backup(destination)
            if destination.execute("PRAGMA quick_check").fetchone() != ("ok",):
                parser.error(f"Backup failed integrity check: {backup}")
    print(f"Backup created: {backup}")
    if _service_is_listening():
        parser.error("Service restarted during backup; no rows deleted")
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        if inventory(connection) != before:
            parser.error("Database changed during backup; no rows deleted")
        cleanup(connection)
    print(json.dumps({"database": str(path), "dry_run": False, "after": "complete"}))


if __name__ == "__main__":
    main()
