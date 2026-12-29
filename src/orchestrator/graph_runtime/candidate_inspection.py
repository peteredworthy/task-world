"""Read bounded candidate facts from prepared Git objects before publication."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from orchestrator.git import (
    PreparedSnapshot,
    SnapshotResult,
    WorktreeError,
    git_command,
    verify_snapshot_ref,
)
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
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from orchestrator.graph_runtime.snapshot_checkout import snapshot_git_environment


class CandidateFileRead(BaseModel):
    """A byte range the runtime verified before exposing an isolated checkout."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str
    blob_oid: str
    sha256: str
    start_byte: int
    end_byte: int


class CandidateReads(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    file_state_record_id: str
    snapshot_id: str
    commit_sha: str
    tree_sha: str
    files: tuple[CandidateFileRead, ...]


def read_large_candidate_entries(
    worktree_path: str | Path, inspection: CandidateInspection
) -> CandidateReads:
    """Read only exact, already selected Git blobs that did not fit the event.

    The checkout verifier independently compares all materialized files against
    the accepted tree. This receipt records runtime reads, not model behavior.
    """
    try:
        snapshot = verify_snapshot_ref(
            worktree_path,
            inspection.snapshot_id,
            expected_ref=inspection.snapshot_ref,
            expected_commit_sha=inspection.commit_sha,
            expected_tree_sha=inspection.tree_sha,
        )
        reads: list[CandidateFileRead] = []
        source = {item.boundary.path: item.boundary for item in inspection.staged_source_paths}
        for item in inspection.entries:
            if item.file_type != "file" or item.unavailable_reason != "content_byte_limit":
                continue
            path = item.path
            oid = item.blob_oid
            if not oid or item.size_bytes is None or item.omitted_bytes != item.size_bytes:
                raise WorktreeError(f"incomplete candidate blob identity for {path!r}")
            raw = _git(
                worktree_path, ["ls-tree", "-z", snapshot.tree_sha, "--", ":(literal)" + path]
            )
            if raw != f"{item.mode} blob {oid}\t{path}\0".encode("utf-8", errors="surrogateescape"):
                raise WorktreeError(f"candidate blob differs at {path!r}")
            size = int(_git(worktree_path, ["cat-file", "-s", oid]))
            if size != item.size_bytes:
                raise WorktreeError(f"candidate blob size differs at {path!r}")
            # Hash the complete Git object in bounded chunks. No live checkout
            # path enters this read, even when the source is a dirty worktree.
            digest = _blob_sha256(worktree_path, oid, size)
            if path in source and source[path].fingerprint != "sha256:" + digest:
                raise WorktreeError(f"staged fingerprint differs at {path!r}")
            reads.append(
                CandidateFileRead(
                    path=path, blob_oid=oid, start_byte=0, end_byte=size, sha256=digest
                )
            )
        if not reads:
            raise WorktreeError("candidate has no eligible omitted files")
        return CandidateReads(
            file_state_record_id=inspection.file_state_record_id,
            snapshot_id=snapshot.id,
            tree_sha=snapshot.tree_sha,
            commit_sha=snapshot.commit_sha,
            files=tuple(reads),
        )
    except WorktreeError as error:
        raise InvalidExecutionContractError(
            f"required exact candidate read {inspection.file_state_record_id!r} unavailable: {error}"
        ) from error


def _blob_sha256(worktree: str | Path, oid: str, size: int) -> str:
    # One selected blob at a time. Larger files stay out of memory and the
    # graph event even though the reviewer can read them from its checkout.
    executable = shutil.which("git")
    if executable is None:
        raise WorktreeError("Git executable is unavailable for candidate inspection")
    try:
        with tempfile.TemporaryFile() as stream:
            subprocess.run(
                git_command(worktree, "cat-file", "blob", oid, executable=executable),
                close_fds=False,
                env=snapshot_git_environment(),
                stdout=stream,
                stderr=subprocess.PIPE,
                check=True,
                timeout=30,
            )
            if stream.tell() != size:
                raise WorktreeError("candidate blob read was incomplete")
            stream.seek(0)
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, subprocess.SubprocessError) as error:
        raise WorktreeError("could not read exact candidate blob") from error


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
    inspected = eligible[:MAX_INSPECTION_PATHS]
    # Listed through the commit, whose tree is compared with the prepared one below.
    listed = _list_tree_paths(worktree_path, prepared.commit_sha, [item.path for item in inspected])
    objects = _read_objects(
        worktree_path,
        [
            prepared.commit_sha + "^{tree}",
            *(
                oid
                for _mode, object_type, oid, size in listed.values()
                if object_type == "blob" and int(size) <= MAX_INSPECTION_BLOB_BYTES
            ),
        ],
    )
    actual_tree, _tree_content = objects[prepared.commit_sha + "^{tree}"]
    if actual_tree != prepared.tree_sha:
        raise WorktreeError("candidate inspection prepared tree does not match its commit")
    for entry in inspected:
        found = listed.get(entry.path)
        # A folder that replaced a file. The files in it have entries of their own.
        if found is None or found[1] == "tree":
            observed.append(
                CandidateInspectionEntry(
                    path=entry.path,
                    file_type="absent",
                    unavailable_reason="absent_from_candidate_tree",
                )
            )
            continue
        mode, object_type, oid, size_text = found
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
        size = int(size_text)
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
        _blob_oid, content = objects[oid]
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


def _list_tree_paths(
    worktree_path: str | Path, commit_sha: str, paths: list[str]
) -> dict[str, tuple[str, str, str, str]]:
    """Map each listed path to its mode, type, object ID and blob size (`-` for a tree)."""
    if not paths:
        return {}
    # `-r -t` lists a requested directory even beside a requested path inside it.
    listing = _git(
        worktree_path,
        ["ls-tree", "-r", "-t", "-l", "-z", commit_sha, "--", *(":(literal)" + p for p in paths)],
    )
    listed: dict[str, tuple[str, str, str, str]] = {}
    for record in listing.split(b"\0"):
        header, separator, path = record.partition(b"\t")
        if separator:
            mode, object_type, oid, size = header.decode("ascii").split()
            if object_type == "blob" and not size.isdigit():
                raise WorktreeError("candidate inspection could not read immutable Git objects")
            listed[path.decode("utf-8", errors="surrogateescape")] = (mode, object_type, oid, size)
    return listed


def _read_objects(worktree_path: str | Path, names: list[str]) -> dict[str, tuple[str, bytes]]:
    """Read the object ID and content of every name in one Git process."""
    output = _git(
        worktree_path,
        ["cat-file", "--batch"],
        stdin="".join(f"{name}\n" for name in names).encode("ascii"),
    )
    objects: dict[str, tuple[str, bytes]] = {}
    position = 0
    for name in names:
        header_end = output.find(b"\n", position)
        header = output[position:header_end].split(b" ")
        if header_end < 0 or len(header) != 3:
            raise WorktreeError("candidate inspection could not read immutable Git objects")
        content_end = header_end + 1 + int(header[2])
        objects[name] = (header[0].decode("ascii"), output[header_end + 1 : content_end])
        position = content_end + 1
    return objects


def _git(worktree_path: str | Path, args: list[str], *, stdin: bytes | None = None) -> bytes:
    executable = shutil.which("git")
    if executable is None:
        raise WorktreeError("Git executable is unavailable for candidate inspection")
    environment = {**snapshot_git_environment(), "GIT_TERMINAL_PROMPT": "0"}
    try:
        result = subprocess.run(
            git_command(worktree_path, *args, executable=executable),
            close_fds=False,
            input=stdin,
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
