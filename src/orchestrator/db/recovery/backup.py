"""Database backup and restore with journal replay markers."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from contextlib import closing
from tempfile import TemporaryDirectory
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from orchestrator.db.access.connection import create_engine, init_db
from orchestrator.db.format import DATABASE_FORMAT_VERSION, UnsupportedPersistenceFormatError

from orchestrator.db.access.jsonl_outbox import discover_journal_segments


@dataclass
class BackupMetadata:
    """Metadata captured alongside a database backup."""

    backup_timestamp: datetime
    db_path: str
    journal_path: str | None
    journal_sequence_marker: int  # max sequence_number in journal at backup time
    backup_id: str  # unique identifier for this backup
    notes: str = ""


class BackupError(Exception):
    """Raised when backup or restore operations fail."""


async def create_backup(
    db_path: Path,
    backup_dir: Path,
    journal_path: Path | None = None,
    notes: str = "",
) -> BackupMetadata:
    """Create a database backup with journal replay marker.

    Copies the database file and writes a .backup-meta.json alongside it
    containing the journal sequence marker for replay start point.

    Args:
        db_path: Path to the SQLite database file.
        backup_dir: Directory to write the backup into.
        journal_path: Path to the JSONL journal file.
        notes: Optional notes about this backup.

    Returns:
        BackupMetadata with the backup details.

    Raises:
        BackupError: If the database file doesn't exist or backup fails.
    """
    if not db_path.exists():
        raise BackupError(f"Database file not found: {db_path}")

    backup_dir.mkdir(parents=True, exist_ok=True)

    # Generate backup ID from timestamp
    now = datetime.now(timezone.utc)
    backup_id = now.strftime("%Y%m%dT%H%M%SZ")

    # Copy database
    backup_db_path = backup_dir / f"orchestrator-{backup_id}.db"
    if db_path.with_name(db_path.name + "-wal").exists():
        # An open connection may hold commits that are only in the WAL, so the
        # main file alone can be behind. Let SQLite copy both.
        try:
            backup_db_path.touch(mode=0o600)
            shutil.copymode(db_path, backup_db_path)
            with (
                closing(sqlite3.connect(db_path)) as source,
                closing(sqlite3.connect(backup_db_path)) as target,
            ):
                source.backup(target)
        except sqlite3.Error as exc:
            raise BackupError(f"Backup failed: {exc}") from exc
    else:
        shutil.copy2(str(db_path), str(backup_db_path))

    # Read max sequence from journal
    journal_sequence_marker = -1
    if journal_path:
        journal_sequence_marker = scan_max_sequence(journal_path)

    metadata = BackupMetadata(
        backup_timestamp=now,
        db_path=str(backup_db_path),
        journal_path=str(journal_path) if journal_path else None,
        journal_sequence_marker=journal_sequence_marker,
        backup_id=backup_id,
        notes=notes,
    )

    # Write metadata file
    meta_path = backup_dir / f"orchestrator-{backup_id}.backup-meta.json"
    meta_dict = {
        "backup_timestamp": metadata.backup_timestamp.isoformat(),
        "db_path": metadata.db_path,
        "journal_path": metadata.journal_path,
        "journal_sequence_marker": metadata.journal_sequence_marker,
        "backup_id": metadata.backup_id,
        "notes": metadata.notes,
    }
    meta_path.write_text(json.dumps(meta_dict, indent=2))

    return metadata


class _RestoreManifest(BaseModel):
    """Validate every returned field before a restore can replace a file."""

    model_config = ConfigDict(strict=True)

    backup_timestamp: datetime
    db_path: str = Field(min_length=1)
    journal_path: str | None = None
    journal_sequence_marker: int = Field(default=-1, ge=-1)
    backup_id: str = "unknown"
    notes: str = ""

    @field_validator("backup_timestamp", mode="before")
    @classmethod
    def parse_timestamp(cls, value: object) -> datetime:
        if not isinstance(value, str):
            raise ValueError("backup_timestamp must be an ISO datetime string")
        return datetime.fromisoformat(value)


def _restore_path(path: Path, *, required: bool) -> Path:
    """Resolve parent aliases while refusing ambiguous final file entries."""
    try:
        resolved = path.parent.resolve() / path.name
    except RuntimeError as exc:
        raise BackupError(f"Backup refused: cannot resolve restore path {path}: {exc}") from exc
    try:
        info = resolved.lstat()
    except FileNotFoundError:
        if required:
            raise BackupError(f"Backup file not found: {resolved}") from None
        return resolved
    if not stat.S_ISREG(info.st_mode):
        raise BackupError(
            f"Backup refused: restore paths must be regular files, not symbolic links "
            f"or directories: {resolved}. Use distinct regular files and a fresh target path."
        )
    return resolved


def _check_restore_paths(manifest: Path, source: Path, target: Path) -> None:
    """Never open a target or consume its SQLite recovery evidence."""
    paths = (
        _restore_path(manifest, required=True),
        _restore_path(source, required=True),
        _restore_path(target, required=False),
    )
    for index, path in enumerate(paths):
        for other in paths[index + 1 :]:
            if path == other or (other.exists() and path.samefile(other)):
                raise BackupError(
                    f"Backup refused: metadata, backup database and target must be distinct "
                    f"files: {path}, {other}. Use a fresh target path."
                )
    source, target = paths[1], paths[2]
    for database in (source, target):
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = database.with_name(database.name + suffix)
            if database == source and sidecar == target:
                raise BackupError(
                    f"Backup refused: target occupies a backup database recovery companion "
                    f"path: {target}. Use a fresh target path outside the backup's recovery files."
                )
            # lstat catches dangling links and all other directory entries too.
            try:
                sidecar.lstat()
            except FileNotFoundError:
                continue
            raise BackupError(
                f"Backup refused: SQLite recovery sidecar exists at {sidecar}. "
                "Stop all database writers. Retain the database and recovery files; "
                "use a fresh target path or a verified standalone backup. "
                "A killed server leaves these files; the next clean shutdown removes them."
            )


def _replace_restore_candidate(candidate: Path, manifest: Path, source: Path, target: Path) -> None:
    _check_restore_paths(manifest, source, target)
    os.replace(candidate, target)


async def restore_backup(
    backup_meta_path: Path,
    target_db_path: Path,
) -> BackupMetadata:
    """Restore a standalone current backup with all database writers stopped.

    Refuse source/target SQLite recovery entries and aliased inputs without
    opening the target. Validate metadata and an isolated candidate before
    replacing a safe existing or fresh target. The final filesystem check is
    not a lock: callers must keep every writer stopped throughout restore.
    """
    try:
        if not await asyncio.to_thread(os.path.lexists, backup_meta_path):
            raise BackupError(f"Backup metadata not found: {backup_meta_path}")
        manifest_path = await asyncio.to_thread(_restore_path, backup_meta_path, required=True)
        try:
            manifest = _RestoreManifest.model_validate_json(
                await asyncio.to_thread(manifest_path.read_text)
            )
        except (ValidationError, UnicodeError) as exc:
            raise BackupError(f"Invalid backup metadata: {exc}") from exc
        metadata = BackupMetadata(**manifest.model_dump())
        backup_db_path = Path(manifest.db_path)
        # Backups can be relocated with their manifest. A dangling symlink is
        # evidence to refuse, not a missing file that permits fallback.
        if not await asyncio.to_thread(os.path.lexists, backup_db_path):
            backup_db_path = manifest_path.parent / backup_db_path.name
        source = await asyncio.to_thread(_restore_path, backup_db_path, required=True)
        target = await asyncio.to_thread(_restore_path, target_db_path, required=False)
        await asyncio.to_thread(_check_restore_paths, manifest_path, source, target)

        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        # Candidate SQLite recovery/checkpointing is isolated from both inputs.
        with TemporaryDirectory(prefix="graph-restore-", dir=target.parent) as staging:
            candidate = Path(staging) / "candidate.db"
            await asyncio.to_thread(shutil.copy2, source, candidate)
            engine = create_engine(candidate)
            try:
                async with engine.connect() as connection:
                    version = (await connection.execute(text("PRAGMA user_version"))).scalar_one()
                    if version != DATABASE_FORMAT_VERSION:
                        raise UnsupportedPersistenceFormatError(
                            f"Unsupported backup database format {version}"
                        )
                await init_db(engine)
                async with engine.connect() as connection:
                    await connection.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
            finally:
                await engine.dispose()
            # Recheck after candidate validation, immediately before replacing.
            # This closes the ordinary validation window without claiming to
            # exclude a concurrent writer: stopped writers remain a precondition.
            await asyncio.to_thread(
                _replace_restore_candidate, candidate, manifest_path, source, target
            )
    except (OSError, ValueError, UnsupportedPersistenceFormatError, SQLAlchemyError) as exc:
        raise BackupError(f"Backup refused: {exc}") from exc
    return metadata


def scan_max_sequence(journal_path: Path) -> int:
    """Scan active and archived journal segments for the highest position."""
    max_seq = -1
    paths = [segment.path for segment in discover_journal_segments(journal_path)]
    if journal_path.exists():
        paths.append(journal_path)
    for path in paths:
        try:
            with open(path) as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    record = cast("dict[str, object]", entry)
                    seq = record.get("position", -1)
                    if type(seq) is int and seq > max_seq:
                        max_seq = seq
        except OSError:
            continue
    return max_seq
