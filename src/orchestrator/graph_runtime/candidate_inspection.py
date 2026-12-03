"""Read bounded candidate facts from prepared Git objects before publication."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path

from orchestrator.git import PreparedSnapshot, SnapshotResult, WorktreeError
from orchestrator.graph import (
    CandidateInspection,
    CandidateInspectionEntry,
    CandidateInspectionPathAuthority,
    FileEntry,
    FileStateClassification,
    MAX_INSPECTION_BLOB_BYTES,
    MAX_INSPECTION_ENCODED_BYTES,
    MAX_INSPECTION_PATHS,
    MAX_INSPECTION_TOTAL_BYTES,
    inspection_path_is_eligible,
    RunnerBoundaryEntry,
)


def capture_candidate_inspection(
    worktree_path: str | Path,
    prepared: PreparedSnapshot | SnapshotResult,
    classification: FileStateClassification,
    *,
    file_state_record_id: str,
    boundary_entries: tuple[RunnerBoundaryEntry, ...] | None = None,
) -> CandidateInspection:
    """Inspect only classified eligible changed paths; never follow working-tree links."""
    entries = [FileEntry.model_validate(entry.to_record()) for entry in classification.paths]
    eligible = sorted(
        (entry for entry in entries if inspection_path_is_eligible(entry)),
        key=lambda entry: entry.path,
    )
    manifest = {entry.path: entry for entry in boundary_entries or ()}
    authorities: list[CandidateInspectionPathAuthority] = []
    if boundary_entries is not None:
        for entry in eligible[:MAX_INSPECTION_PATHS]:
            authority = manifest.get(entry.path)
            if authority is None or authority.kind != entry.source:
                raise WorktreeError("candidate inspection source is absent from staged manifest")
            authorities.append(
                CandidateInspectionPathAuthority.model_validate(
                    {"boundary": authority, "classification": entry.classification}
                )
            )
    observed: list[CandidateInspectionEntry] = []
    remaining = MAX_INSPECTION_TOTAL_BYTES
    encoded_remaining = MAX_INSPECTION_ENCODED_BYTES
    actual_tree = (
        _git(worktree_path, ["rev-parse", "--verify", prepared.commit_sha + "^{tree}"])
        .strip()
        .decode("ascii")
    )
    if actual_tree != prepared.tree_sha:
        raise WorktreeError("candidate inspection prepared tree does not match its commit")
    for entry in eligible[:MAX_INSPECTION_PATHS]:
        raw = _git(
            worktree_path, ["ls-tree", "-z", prepared.tree_sha, "--", ":(literal)" + entry.path]
        ).rstrip(b"\0")
        if not raw:
            observed.append(
                CandidateInspectionEntry(
                    path=entry.path,
                    file_type="absent",
                    unavailable_reason="absent_from_candidate_tree",
                )
            )
            continue
        header, _, actual_path = raw.partition(b"\t")
        if actual_path.decode("utf-8", errors="surrogateescape") != entry.path:
            raise WorktreeError("candidate inspection returned a different literal path")
        mode, object_type, oid = header.decode("ascii").split(" ")
        file_type = (
            "symlink" if mode == "120000" else "file" if object_type == "blob" else "submodule"
        )
        if object_type != "blob":
            observed.append(
                CandidateInspectionEntry(
                    path=entry.path,
                    file_type=file_type,
                    mode=mode,
                    blob_oid=oid,
                    unavailable_reason="not_a_blob",
                )
            )
            continue
        size = int(_git(worktree_path, ["cat-file", "-s", oid]).strip())
        if size > MAX_INSPECTION_BLOB_BYTES or size > remaining:
            observed.append(
                CandidateInspectionEntry(
                    path=entry.path,
                    file_type=file_type,
                    mode=mode,
                    blob_oid=oid,
                    size_bytes=size,
                    omitted_bytes=size,
                    unavailable_reason="content_byte_limit",
                )
            )
            continue
        content = _git(worktree_path, ["cat-file", "blob", oid])
        try:
            text = content.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            text = None
        encoded = base64.b64encode(content).decode("ascii")
        encoded_cost = len(encoded) + (
            len(json.dumps(text, ensure_ascii=False).encode("utf-8")) if text is not None else 0
        )
        if encoded_cost > encoded_remaining:
            observed.append(
                CandidateInspectionEntry(
                    path=entry.path,
                    file_type=file_type,
                    mode=mode,
                    blob_oid=oid,
                    size_bytes=size,
                    omitted_bytes=size,
                    unavailable_reason="content_byte_limit",
                )
            )
            continue
        remaining -= len(content)
        encoded_remaining -= encoded_cost
        observed.append(
            CandidateInspectionEntry(
                path=entry.path,
                file_type=file_type,
                mode=mode,
                blob_oid=oid,
                size_bytes=size,
                bytes_base64=encoded,
                utf8_valid=text is not None,
                utf8_text=text,
                content_complete=True,
            )
        )
    return CandidateInspection(
        file_state_record_id=file_state_record_id,
        snapshot_id=prepared.id,
        commit_sha=prepared.commit_sha,
        tree_sha=prepared.tree_sha,
        snapshot_ref=prepared.ref,
        eligible_path_count=len(eligible),
        excluded_path_count=len(entries) - len(eligible),
        omitted_path_count=max(0, len(eligible) - MAX_INSPECTION_PATHS),
        entries=tuple(observed),
        coverage=(
            "classified_staged_source_paths_only"
            if boundary_entries is not None
            else "classified_changed_source_paths_only"
        ),
        staged_source_paths=tuple(authorities),
    )


def _git(worktree_path: str | Path, args: list[str]) -> bytes:
    executable = shutil.which("git")
    if executable is None:
        raise WorktreeError("Git executable is unavailable for candidate inspection")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"})
    try:
        result = subprocess.run(
            [executable, *args],
            cwd=worktree_path,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorktreeError("candidate inspection could not read immutable Git objects") from error
    if result.returncode != 0:
        raise WorktreeError("candidate inspection could not read immutable Git objects")
    return result.stdout
