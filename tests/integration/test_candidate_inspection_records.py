"""Canonical candidate observations use immutable Git bytes and finite bounds."""

from __future__ import annotations

import base64
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from orchestrator.git import WorktreeError, prepare_snapshot
from orchestrator.graph import (
    FileStateRecord,
    MAX_INSPECTION_BLOB_BYTES,
    MAX_INSPECTION_ENCODED_BYTES,
    MAX_INSPECTION_PATHS,
    candidate_inspection_digest,
    candidate_inspection_from_file_state,
)
from orchestrator.graph_runtime.file_state import (
    capture_file_state_boundary,
    capture_worktree_file_state_baseline,
    file_state_output_record,
)
from orchestrator.graph_runtime.candidate_inspection import read_large_candidate_entries
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from tests.integration.test_graph_decision_runtime import _init_repo


pytestmark = pytest.mark.graph_qualification


def _record(worktree: Path, baseline: Any = None) -> FileStateRecord:
    boundary = capture_file_state_boundary(
        worktree_path=worktree,
        run_id="inspection",
        node_id="worker",
        execution_id="execution",
        base_snapshot_id="base",
        baseline=baseline,
    )
    assert boundary.rejection_record is None
    prepared = prepare_snapshot(worktree, "inspection", snapshot_id="inspection")
    return FileStateRecord.model_validate(
        file_state_output_record(
            boundary,
            prepared,
            node_id="worker",
            execution_id="execution",
            base_snapshot_id="base",
            worktree_path=worktree,
        )
    )


def test_inspection_reads_prepared_blob_and_preserves_binary_mode_and_exact_bytes(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "repo"
    _init_repo(worktree)
    baseline = capture_worktree_file_state_baseline(worktree)
    path = worktree / "README.md"
    data = b"\xff\x00exact candidate\n"
    path.write_bytes(data)
    path.chmod(0o755)
    record = _record(worktree, baseline)
    path.write_text("later live-tree mutation\n")
    path.chmod(0o644)
    inspection = candidate_inspection_from_file_state(record)
    assert inspection is not None
    entry = inspection.entries[0]
    assert (entry.path, entry.mode, entry.file_type, entry.utf8_valid) == (
        "README.md",
        "100755",
        "file",
        False,
    )
    assert base64.b64decode(entry.bytes_base64 or "", validate=True) == data
    assert inspection.tree_sha == record.git.tree_sha


def test_wrong_tree_inspection_refuses_without_reopening_candidate_repository(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "repo"
    _init_repo(worktree)
    baseline = capture_worktree_file_state_baseline(worktree)
    (worktree / "README.md").write_text("accepted bytes\n")
    payload = deepcopy(_record(worktree, baseline).model_dump(mode="json"))
    summary = payload["git"]["diff_summary"]
    inspection = summary["candidate_inspection"]
    inspection["tree_sha"] = "0" * 40
    summary["candidate_inspection_sha256"] = candidate_inspection_digest(inspection)
    with pytest.raises(ValueError):
        candidate_inspection_from_file_state(FileStateRecord.model_validate(payload))


def test_oversized_content_remains_unavailable_instead_of_a_utf8_or_bytes_claim(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "repo"
    _init_repo(worktree)
    baseline = capture_worktree_file_state_baseline(worktree)
    size = MAX_INSPECTION_BLOB_BYTES + 1
    (worktree / "README.md").write_bytes(b"a" * size)
    inspection = candidate_inspection_from_file_state(_record(worktree, baseline))
    assert inspection is not None
    entry = inspection.entries[0]
    assert entry.mode == "100644"
    assert entry.size_bytes == entry.omitted_bytes == size
    assert entry.content_complete is False
    assert entry.utf8_valid is entry.utf8_text is entry.bytes_base64 is None
    assert entry.unavailable_reason == "content_byte_limit"
    # Before publication there is no authorized checkout. Even identical
    # working bytes cannot replace a missing durable candidate reference.
    with pytest.raises(InvalidExecutionContractError, match=inspection.file_state_record_id):
        read_large_candidate_entries(worktree, inspection)


def test_inspection_excludes_sensitive_names_and_caches_and_bounds_path_inventory(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "repo"
    _init_repo(worktree)
    baseline = capture_worktree_file_state_baseline(worktree)
    for n in range(MAX_INSPECTION_PATHS + 3):
        (worktree / f"source-{n:02d}.txt").write_text("small\n")
    (worktree / ".env").write_text("AAAAAAAA")
    (worktree / ".claude").mkdir()
    (worktree / ".claude" / "settings.local.json").write_text("{}\n")
    inspection = candidate_inspection_from_file_state(_record(worktree, baseline))
    assert inspection is not None
    assert len(inspection.entries) == MAX_INSPECTION_PATHS
    assert inspection.omitted_path_count == 3
    assert inspection.excluded_path_count >= 2
    assert all(not entry.path.startswith(".") for entry in inspection.entries)


def test_internal_symlink_inspection_reads_link_blob_without_following_target(
    tmp_path: Path,
) -> None:
    worktree = tmp_path / "repo"
    _init_repo(worktree)
    baseline = capture_worktree_file_state_baseline(worktree)
    (worktree / "link.txt").symlink_to("README.md")
    inspection = candidate_inspection_from_file_state(_record(worktree, baseline))
    assert inspection is not None
    entry = inspection.entries[0]
    assert entry.file_type == "symlink" and entry.mode == "120000"
    assert base64.b64decode(entry.bytes_base64 or "") == b"README.md"


def test_inspection_refuses_prepared_tree_identity_mismatch(tmp_path: Path) -> None:
    from dataclasses import replace

    worktree = tmp_path / "repo"
    _init_repo(worktree)
    (worktree / "README.md").write_text("changed\n")
    boundary = capture_file_state_boundary(
        worktree_path=worktree, run_id="r", node_id="w", execution_id="e", base_snapshot_id="b"
    )
    snapshot = prepare_snapshot(worktree, "inspection", snapshot_id="inspection")
    with pytest.raises(WorktreeError, match="tree does not match"):
        file_state_output_record(
            boundary,
            replace(snapshot, tree_sha="0" * 40),
            node_id="w",
            execution_id="e",
            base_snapshot_id="b",
            worktree_path=worktree,
        )


def test_inspection_stops_before_its_serialized_content_outgrows_the_event(
    tmp_path: Path,
) -> None:
    """Control characters escape six-fold in JSON, so raw bytes alone are no bound."""
    import json

    worktree = tmp_path / "repo"
    _init_repo(worktree)
    baseline = capture_worktree_file_state_baseline(worktree)
    for name in ("a.txt", "b.txt", "c.txt"):
        (worktree / name).write_bytes(b"\x01" * 2_000)

    inspection = candidate_inspection_from_file_state(_record(worktree, baseline))

    assert inspection is not None
    complete = [entry for entry in inspection.entries if entry.content_complete]
    omitted = [entry for entry in inspection.entries if not entry.content_complete]
    assert complete and omitted
    assert all(entry.unavailable_reason == "content_byte_limit" for entry in omitted)
    serialized = sum(
        len(entry.bytes_base64 or "")
        + len(json.dumps(entry.utf8_text, ensure_ascii=False).encode("utf-8"))
        for entry in complete
    )
    assert serialized <= MAX_INSPECTION_ENCODED_BYTES
