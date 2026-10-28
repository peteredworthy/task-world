"""Offline restore acceptance at the public CLI, with real SQLite crash state."""

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from click.testing import CliRunner
import pytest

from orchestrator.cli import cli
from orchestrator.db import (
    RunStateProjector,
    SqliteEventStore,
    create_backup,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.workflow import RunCreated


pytestmark = pytest.mark.graph_qualification


async def _create_current_database(path: Path, run_id: str | None = None) -> None:
    engine = create_engine(path)
    try:
        await init_db(engine)
        if run_id:
            async with create_session_factory(engine)() as session:
                event = RunCreated(run_id=run_id, repo_name=run_id)
                await SqliteEventStore(session).append(event)
                await RunStateProjector().handle(event, session)
                await session.commit()
    finally:
        await engine.dispose()


@pytest.fixture()
def backup_manifest(tmp_path: Path) -> Path:
    async def prepare() -> Path:
        source = tmp_path / "source.db"
        await _create_current_database(source, "from-backup")
        metadata = await create_backup(source, tmp_path / "backup")
        return tmp_path / "backup" / f"orchestrator-{metadata.backup_id}.backup-meta.json"

    return asyncio.run(prepare())


def _backup_path(manifest: Path) -> Path:
    return Path(json.loads(manifest.read_text())["db_path"])


def _snapshot(directory: Path) -> dict[str, bytes | str]:
    """Read evidence without opening SQLite and triggering recovery."""
    return {
        str(path.relative_to(directory)): (
            f"symlink:{os.readlink(path)}"
            if path.is_symlink()
            else "directory"
            if path.is_dir()
            else path.read_bytes()
        )
        for path in directory.rglob("*")
    }


def _invoke_restore(manifest: Path, target: Path):
    return CliRunner().invoke(
        cli,
        [
            "--json",
            "--db",
            str(target),
            "db",
            "restore-backup",
            str(manifest),
            "--target-db",
            str(target),
        ],
    )


def _assert_refused_unchanged(manifest: Path, target: Path, directory: Path, message: str) -> None:
    before = _snapshot(directory)
    result = _invoke_restore(manifest, target)
    # Snapshot immediately: reopening SQLite would itself consume recovery state.
    after = _snapshot(directory)
    assert result.exit_code == 1, (result.output, result.exception)
    assert "Error:" in result.output
    assert message in result.output
    assert after == before


def _assert_crashed_target_wal_refused(
    backup_manifest: Path, tmp_path: Path, current_target: bool
) -> None:
    target = tmp_path / "target.db"
    if current_target:
        asyncio.run(_create_current_database(target))
    # A keeper connection prevents checkpoint on writer close; os._exit models
    # a stopped/crashed writer, leaving committed state only in the WAL.
    child = """
import asyncio, os, sqlite3, sys
from orchestrator.db import create_engine, create_session_factory, RunStateProjector, SqliteEventStore
from orchestrator.workflow import RunCreated
path, current = sys.argv[1:]
keeper = sqlite3.connect(path)
keeper.execute('PRAGMA journal_mode=WAL')
if current == 'yes':
    keeper.execute('SELECT COUNT(*) FROM runs').fetchone()
    async def write():
        engine = create_engine(path)
        async with create_session_factory(engine)() as session:
            event = RunCreated(run_id='stale-after-crash', repo_name='old-target')
            await SqliteEventStore(session).append(event)
            await RunStateProjector().handle(event, session)
            await session.commit()
        await engine.dispose()
    asyncio.run(write())
else:
    keeper.execute('CREATE TABLE unsupported_history(value TEXT)')
    keeper.execute("INSERT INTO unsupported_history VALUES ('old')")
    keeper.commit()
os._exit(0)
"""
    subprocess.run(
        [sys.executable, "-c", child, str(target), "yes" if current_target else "no"],
        check=True,
        timeout=15,
    )
    assert Path(f"{target}-wal").stat().st_size > 0
    assert Path(f"{target}-shm").exists()
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "SQLite recovery sidecar")


def test_cli_restore_refuses_current_stale_run_wal(backup_manifest: Path, tmp_path: Path) -> None:
    _assert_crashed_target_wal_refused(backup_manifest, tmp_path, True)


def test_cli_restore_refuses_old_format_crashed_wal(backup_manifest: Path, tmp_path: Path) -> None:
    _assert_crashed_target_wal_refused(backup_manifest, tmp_path, False)


def _assert_nonempty_backup_restored(backup_manifest: Path, tmp_path: Path, existing: bool) -> None:
    target = tmp_path / "target.db"
    if existing:
        asyncio.run(_create_current_database(target, "old-target-run"))
    source_before = _snapshot(backup_manifest.parent)
    result = _invoke_restore(backup_manifest, target)
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output)["restored_db_path"] == str(target)
    assert _snapshot(backup_manifest.parent) == source_before

    async def validate() -> None:
        engine = create_engine(target)
        try:
            await init_db(engine)
        finally:
            await engine.dispose()

    asyncio.run(validate())
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT id FROM runs").fetchall() == [("from-backup",)]


def test_cli_restore_nonempty_backup_into_fresh_target(
    backup_manifest: Path, tmp_path: Path
) -> None:
    _assert_nonempty_backup_restored(backup_manifest, tmp_path, False)


def test_cli_restore_nonempty_backup_into_closed_target(
    backup_manifest: Path, tmp_path: Path
) -> None:
    _assert_nonempty_backup_restored(backup_manifest, tmp_path, True)


def test_cli_restore_refuses_real_crashed_rollback_journal(
    backup_manifest: Path, tmp_path: Path
) -> None:
    target = tmp_path / "target.db"
    child = """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA journal_mode=DELETE')
connection.execute('CREATE TABLE old_history(value TEXT)')
connection.commit()
connection.execute("INSERT INTO old_history VALUES ('uncommitted')")
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", child, str(target)], check=True, timeout=15)
    assert Path(f"{target}-journal").stat().st_size > 0
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "SQLite recovery sidecar")


def test_cli_restore_allows_parent_directory_alias(backup_manifest: Path, tmp_path: Path) -> None:
    alias = tmp_path / "parent-alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    target = alias / "restored.db"
    result = _invoke_restore(backup_manifest, target)
    assert result.exit_code == 0, (result.output, result.exception)
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT id FROM runs").fetchall() == [("from-backup",)]


def test_cli_restore_refuses_absent_source_companion_through_parent_alias(
    backup_manifest: Path, tmp_path: Path
) -> None:
    source = _backup_path(backup_manifest)
    alias = tmp_path / "backup-parent-alias"
    alias.symlink_to(source.parent, target_is_directory=True)
    target = alias / f"{source.name}-wal"
    assert not target.exists()
    before = _snapshot(tmp_path)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from orchestrator.cli import cli; cli()",
            "--json",
            "--db",
            str(target),
            "db",
            "restore-backup",
            str(backup_manifest),
            "--target-db",
            str(target),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    after = _snapshot(tmp_path)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "recovery companion" in result.stderr
    assert "fresh target path" in result.stderr
    assert after == before
