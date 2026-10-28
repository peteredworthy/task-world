"""Restore refuses unsafe files and invalid metadata before changing evidence."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from orchestrator.db import BackupError, create_backup, create_engine, init_db, restore_backup


@pytest.fixture()
def backup_manifest(tmp_path: Path) -> Path:
    async def prepare() -> Path:
        source = tmp_path / "source.db"
        engine = create_engine(source)
        try:
            await init_db(engine)
        finally:
            await engine.dispose()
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


def _assert_refused_unchanged(manifest: Path, target: Path, directory: Path, message: str) -> None:
    before = _snapshot(directory)
    with pytest.raises(BackupError, match=message):
        asyncio.run(restore_backup(manifest, target))
    # Never reopen SQLite before comparing: it could consume the evidence.
    assert _snapshot(directory) == before


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("target_exists", [True, False], ids=["existing", "orphan"])
@pytest.mark.parametrize("entry_kind", ["file", "dangling-symlink", "directory"])
def test_restore_preserves_every_target_recovery_entry(
    backup_manifest: Path, tmp_path: Path, suffix: str, target_exists: bool, entry_kind: str
) -> None:
    target = tmp_path / "target.db"
    if target_exists:
        target.write_bytes(b"target evidence")
    sidecar = Path(f"{target}{suffix}")
    if entry_kind == "file":
        sidecar.write_bytes(b"recovery evidence")
    elif entry_kind == "dangling-symlink":
        sidecar.symlink_to(tmp_path / "missing-recovery-evidence")
    else:
        sidecar.mkdir()
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "SQLite recovery sidecar")


@pytest.mark.parametrize(
    "field,value",
    [
        ("backup_timestamp", "not-a-date"),
        ("backup_timestamp", None),
        ("db_path", None),
        ("journal_sequence_marker", "wrong"),
        ("journal_sequence_marker", -2),
        ("backup_id", []),
        ("journal_path", 1),
        ("notes", {}),
    ],
)
def test_restore_invalid_metadata_preserves_existing_target(
    backup_manifest: Path, tmp_path: Path, field: str, value: object
) -> None:
    metadata = json.loads(backup_manifest.read_text())
    metadata[field] = value
    backup_manifest.write_text(json.dumps(metadata))
    target = tmp_path / "target.db"
    target.write_bytes(b"preserve me even if source is valid")
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "metadata")


@pytest.mark.parametrize("content", ["[]", "{}", '"scalar"', "not-json"])
def test_restore_invalid_manifest_shape_is_a_backup_error(
    backup_manifest: Path, tmp_path: Path, content: str
) -> None:
    backup_manifest.write_text(content)
    target = tmp_path / "target.db"
    target.write_bytes(b"preserve invalid-manifest target")
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "metadata")


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_restore_refuses_source_recovery_entries_without_mutating_source(
    backup_manifest: Path, tmp_path: Path, suffix: str
) -> None:
    Path(f"{_backup_path(backup_manifest)}{suffix}").write_bytes(b"source recovery evidence")
    target = tmp_path / "target.db"
    target.write_bytes(b"target evidence")
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "SQLite recovery sidecar")


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
@pytest.mark.parametrize("parent_alias", [False, True], ids=["direct", "parent-alias"])
def test_restore_refuses_absent_source_companion_as_target(
    backup_manifest: Path, tmp_path: Path, suffix: str, parent_alias: bool
) -> None:
    source = _backup_path(backup_manifest)
    target = source.with_name(source.name + suffix)
    if parent_alias:
        alias = tmp_path / "alias-parent"
        alias.symlink_to(source.parent, target_is_directory=True)
        target = alias / target.name
    assert not target.exists()
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "recovery companion")


@pytest.mark.parametrize("alias_kind", ["same-path", "hardlink", "symlink", "parent-symlink"])
@pytest.mark.parametrize("input_kind", ["database", "metadata"])
def test_restore_refuses_target_aliases_of_recovery_inputs(
    backup_manifest: Path, tmp_path: Path, alias_kind: str, input_kind: str
) -> None:
    source = _backup_path(backup_manifest) if input_kind == "database" else backup_manifest
    target = tmp_path / "target.db"
    if alias_kind == "same-path":
        target = source
    elif alias_kind == "hardlink":
        target.hardlink_to(source)
    elif alias_kind == "symlink":
        target.symlink_to(source)
    else:
        alias_parent = tmp_path / "alias-parent"
        alias_parent.symlink_to(source.parent, target_is_directory=True)
        target = alias_parent / source.name
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "Backup refused")


@pytest.mark.parametrize("input_kind", ["database", "metadata"])
@pytest.mark.parametrize("entry_kind", ["symlink", "directory"])
def test_restore_refuses_nonregular_source_inputs(
    backup_manifest: Path, tmp_path: Path, input_kind: str, entry_kind: str
) -> None:
    original = _backup_path(backup_manifest) if input_kind == "database" else backup_manifest
    moved = original.with_name("preserved-" + original.name)
    original.rename(moved)
    if entry_kind == "symlink":
        original.symlink_to(moved)
    else:
        original.mkdir()
    target = tmp_path / "target.db"
    target.write_bytes(b"target evidence")
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "Backup refused")


@pytest.mark.parametrize("entry_kind", ["directory", "dangling-symlink", "blocked-parent"])
def test_restore_reports_invalid_target_filesystem_as_backup_error(
    backup_manifest: Path, tmp_path: Path, entry_kind: str
) -> None:
    target = tmp_path / "target.db"
    if entry_kind == "directory":
        target.mkdir()
    elif entry_kind == "dangling-symlink":
        target.symlink_to(tmp_path / "missing-target")
    else:
        target.write_bytes(b"parent is a file")
        target = target / "child.db"
    _assert_refused_unchanged(backup_manifest, target, tmp_path, "Backup refused")
