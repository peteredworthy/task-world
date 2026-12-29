"""Effectful file-state boundary collection for graph runtime callbacks."""

from __future__ import annotations

import hashlib
import math
import os
import shutil
import subprocess
from dataclasses import dataclass, replace
from fnmatch import fnmatch
from pathlib import Path
from typing import cast

from orchestrator.git import (
    NOTICE_LEFT_OUT_FILES_ON_DISK,
    PreparedSnapshot,
    SnapshotResult,
    WorktreeError,
    delete_snapshot_ref,
    git_command,
    read_blobs,
    snapshot,
)
from orchestrator.graph import (
    INSPECTION_KEY,
    candidate_inspection_digest,
    FileStateRecord,
    FileStateClassification,
    FileStatePath,
    FileStatePathKind,
    FileStatePolicy,
    PathClassification,
    WorktreeStatus,
    RunnerBoundaryEntry,
    classify_file_state,
    default_file_state_policy,
    secret_name_matches,
)
from orchestrator.graph_runtime.candidate_inspection import capture_candidate_inspection


_LINK_MODE = "120000"
_FILE_MODES = frozenset({"100644", "100755", _LINK_MODE})


@dataclass(frozen=True)
class FileStateBoundaryResult:
    classification: FileStateClassification
    output_record: dict[str, object] | None
    rejection_record: dict[str, object] | None
    snapshot_result: SnapshotResult | None
    force_include_paths: tuple[str, ...] = ()
    inspection_classification: FileStateClassification | None = None
    # The whole status read, before the pre-execution baseline is subtracted.
    observed_status: WorktreeStatus | None = None


@dataclass(frozen=True)
class CleanupApplication:
    cleanup_id: str
    superseding_file_state_record: dict[str, object]
    deleted_snapshot_ref: bool


@dataclass(frozen=True)
class AcceptedTrees:
    """The trees whose content the run has already accepted.

    ``baseline`` was captured before this execution's agent started. It is None while
    that capture is being made, and HEAD stands in for it. ``earlier`` holds the
    baselines of the run's other executions, because an execution may bring back a
    file that another one deleted. ``listed`` is what the capture of ``baseline``
    listed: the changes that were already there, not yet committed.
    """

    baseline: str | None = None
    earlier: tuple[str, ...] = ()
    listed: tuple[RunnerBoundaryEntry, ...] = ()

    @property
    def trees(self) -> tuple[str, ...]:
        return self.earlier if self.baseline is None else (self.baseline, *self.earlier)


@dataclass(frozen=True)
class HiddenChanges:
    """What ``git status`` left out, described as it would have been in the status.

    ``classified`` has the same paths in the same order. ``changed`` and ``unchanged``
    tell for any path of the snapshot whether it still holds what the baseline held.
    """

    paths: tuple[FileStatePath, ...] = ()
    classified: tuple[PathClassification, ...] = ()
    changed: frozenset[str] = frozenset()
    unchanged: frozenset[str] = frozenset()


@dataclass(frozen=True)
class WorktreeFileStateBaseline:
    """The pre-execution status used to isolate an execution's file delta."""

    status: WorktreeStatus
    fingerprints: dict[tuple[str, str], str]
    accepted: AcceptedTrees = AcceptedTrees()


def collect_worktree_status(
    worktree_path: str | Path,
    policy: FileStatePolicy | None = None,
) -> WorktreeStatus:
    """Collect git worktree status plus metadata needed by the pure classifier."""
    path = Path(worktree_path)
    active_policy = policy or default_file_state_policy()
    result = _run_git(
        path,
        [
            *NOTICE_LEFT_OUT_FILES_ON_DISK,
            "status",
            "--porcelain=v2",
            "-z",
            "--ignored=matching",
        ],
    )
    tracked: list[FileStatePath] = []
    untracked: list[FileStatePath] = []
    ignored: list[FileStatePath] = []
    records = _porcelain_v2_records(result.stdout)
    ignored_roots = tuple(line[2:].rstrip("/") for line, _ in records if line.startswith("! "))
    left_out = _changed_left_out_files(path, records)
    for line, original_path in records:
        prefix = line[0]
        if prefix == "?":
            relpath = line[2:]
            untracked.extend(
                _paths_with_metadata(
                    path,
                    relpath,
                    "untracked",
                    active_policy,
                    excluded_roots=ignored_roots,
                )
            )
        elif prefix == "!":
            relpath = line[2:]
            ignored.extend(_paths_with_metadata(path, relpath, "ignored", active_policy))
        elif prefix in {"1", "2", "u"}:
            status, relpath = _tracked_status_and_path(line)
            if prefix == "2" and original_path is None and "\t" in relpath:
                relpath, original_path = relpath.split("\t", maxsplit=1)
            tracked.append(
                stored_path_with_metadata(
                    path, relpath, active_policy, status=status, stored=left_out[relpath]
                )
                if relpath in left_out
                else path_with_metadata(path, relpath, "tracked", active_policy, status=status)
            )
            if prefix == "2" and status.startswith("R") and original_path is not None:
                tracked.append(
                    path_with_metadata(
                        path,
                        original_path,
                        "tracked",
                        active_policy,
                        status="renamed_from",
                    )
                )
    return WorktreeStatus(
        tracked_modified=tuple(tracked),
        untracked=tuple(untracked),
        ignored=tuple(ignored),
    )


def capture_file_state_boundary(
    *,
    worktree_path: str | Path,
    run_id: str,
    node_id: str,
    execution_id: str,
    base_snapshot_id: str,
    policy: FileStatePolicy | None = None,
    baseline: WorktreeFileStateBaseline | None = None,
) -> FileStateBoundaryResult:
    """Collect and classify a worker boundary without publishing a snapshot.

    The caller owns the managed snapshot protocol: it prepares the submission
    tree, durably stages its exact identity, and only then publishes the ref.
    Keeping this function ref-free prevents an unowned file-state ref when the
    subsequent callback is rejected or the process stops before staging.
    """
    active_policy = policy or default_file_state_policy()
    status = observed_status = collect_worktree_status(worktree_path, active_policy)
    inspection_classification = classify_file_state(status, active_policy)
    if baseline is not None:
        status = _status_since_baseline(worktree_path, status, baseline)
    classification = classify_file_state(status, active_policy)
    if classification.verdict == "rejected":
        return FileStateBoundaryResult(
            classification=classification,
            output_record=None,
            rejection_record=file_state_rejection_record(
                classification,
                run_id=run_id,
                node_id=node_id,
                execution_id=execution_id,
                base_snapshot_id=base_snapshot_id,
            ),
            snapshot_result=None,
        )

    # Ignored-but-accepted output files are force-included so the snapshot is a
    # faithful, restorable copy of the boundary. Tool caches such as .venv are
    # recorded as file-state evidence but excluded from the snapshot pathspec;
    # otherwise normal dependency directories dominate callback staging.
    force_include_paths = [
        entry.path
        for entry in classification.paths
        if entry.source == "ignored"
        and not entry.rejected
        and entry.classification != "tool_cache"
        and not (Path(worktree_path) / entry.path).is_dir()
        and (Path(worktree_path) / entry.path).exists()
    ]
    return FileStateBoundaryResult(
        classification=classification,
        output_record=None,
        rejection_record=None,
        snapshot_result=None,
        force_include_paths=tuple(force_include_paths),
        inspection_classification=inspection_classification,
        observed_status=observed_status,
    )


def file_state_rejection_record(
    classification: FileStateClassification,
    *,
    run_id: str,
    node_id: str,
    execution_id: str,
    base_snapshot_id: str,
) -> dict[str, object]:
    return {
        "record_kind": "file_state_rejected",
        "run_id": run_id,
        "node_id": node_id,
        "execution_id": execution_id,
        "base_snapshot_id": base_snapshot_id,
        "reason": "file_state_rejected",
        "classifications": [entry.to_record() for entry in classification.paths],
        "rejected_paths": [entry.to_record() for entry in classification.rejected_paths],
        "residue": [entry.to_record() for entry in classification.residue],
    }


def file_state_output_record(
    boundary: FileStateBoundaryResult,
    snapshot: PreparedSnapshot | SnapshotResult,
    *,
    node_id: str,
    execution_id: str,
    base_snapshot_id: str,
    worktree_path: str | Path | None = None,
    inspection_boundary_entries: list[dict[str, str]] | None = None,
    hidden: HiddenChanges = HiddenChanges(),
) -> dict[str, object]:
    """Bind an accepted classification to its already-prepared managed tree.

    ``hidden`` holds the changes that only the capture of that tree could find.
    """
    if boundary.classification.verdict == "rejected":
        raise WorktreeError("rejected file-state boundary cannot own a snapshot")
    classification = _changed_since_baseline(boundary.classification, hidden)
    record = _file_state_output_record(
        classification=classification,
        snapshot_result=SnapshotResult(**snapshot.__dict__),
        node_id=node_id,
        execution_id=execution_id,
        base_snapshot_id=base_snapshot_id,
    )
    if worktree_path is not None:
        listed = {entry["path"] for entry in inspection_boundary_entries or ()}
        inspection = capture_candidate_inspection(
            worktree_path,
            snapshot,
            (
                _with_hidden(
                    boundary.inspection_classification or boundary.classification,
                    tuple(path for path in hidden.classified if path.path in listed),
                )
                if inspection_boundary_entries is not None
                else classification
            ),
            file_state_record_id=f"file-state-{execution_id}",
            boundary_entries=(
                tuple(
                    RunnerBoundaryEntry.model_validate(entry)
                    for entry in inspection_boundary_entries
                )
                if inspection_boundary_entries is not None
                else None
            ),
        ).model_dump(mode="json")
        git = cast(dict[str, object], record["git"])
        git["diff_summary"] = {
            INSPECTION_KEY: inspection,
            INSPECTION_KEY + "_sha256": candidate_inspection_digest(inspection),
        }
    return record


def capture_worktree_file_state_baseline(
    worktree_path: str | Path,
    policy: FileStatePolicy | None = None,
) -> WorktreeFileStateBaseline:
    """Capture the dirty state that existed before a runner starts.

    A graph worktree is shared across sequential task executions. Existing
    files, including runner residue, are not evidence of the next execution
    and must not be re-submitted or checked against that execution's lease.
    """
    active_policy = policy or default_file_state_policy()
    status = collect_worktree_status(worktree_path, active_policy)
    return WorktreeFileStateBaseline(
        status=status,
        fingerprints=_status_fingerprints(worktree_path, status),
    )


def apply_cleanup_requested(
    *,
    worktree_path: str | Path,
    cleanup_request: dict[str, object],
    compromised_record: dict[str, object] | FileStateRecord,
) -> CleanupApplication:
    """Re-snapshot without gatekeeper-secret paths and delete the compromised ref."""
    compromised_payload = _file_state_record_payload(compromised_record)
    cleanup_id = str(cleanup_request.get("cleanup_id", ""))
    paths = _cleanup_paths(cleanup_request)
    old_snapshot_id = str(cleanup_request.get("snapshot_id") or compromised_payload["snapshot_id"])
    snap = snapshot(
        worktree_path,
        f"graph file-state cleanup {cleanup_id}",
        exclude_paths=paths,
    )
    deleted = delete_snapshot_ref(worktree_path, old_snapshot_id)
    return CleanupApplication(
        cleanup_id=cleanup_id,
        superseding_file_state_record=_cleanup_superseding_record(
            compromised_record=compromised_payload,
            cleanup_id=cleanup_id,
            excluded_paths=paths,
            snapshot_result=snap,
        ),
        deleted_snapshot_ref=deleted,
    )


def _changed_since_baseline(
    classification: FileStateClassification, hidden: HiddenChanges
) -> FileStateClassification:
    """Correct a comparison of two statuses by the content of the two snapshots.

    Committing or staging a file changes its status and not the file. One that was
    there before the execution then looks changed, or as if it were gone.
    """
    kept = tuple(path for path in classification.paths if path.path not in hidden.unchanged)
    return _with_hidden(
        replace(classification, paths=kept),
        tuple(path for path in hidden.classified if path.path in hidden.changed),
    )


def _with_hidden(
    classification: FileStateClassification, hidden: tuple[PathClassification, ...]
) -> FileStateClassification:
    """Add changes that status left out. They replace what the status made of their absence."""
    if not hidden:
        return classification
    paths = {path.path for path in hidden}
    kept = (path for path in classification.paths if path.path not in paths)
    return replace(classification, paths=tuple(sorted((*kept, *hidden), key=lambda p: p.path)))


def _file_state_record_payload(record: dict[str, object] | FileStateRecord) -> dict[str, object]:
    if isinstance(record, FileStateRecord):
        return cast(dict[str, object], record.model_dump(mode="json"))
    return record


def _file_state_output_record(
    *,
    classification: FileStateClassification,
    snapshot_result: SnapshotResult,
    node_id: str,
    execution_id: str,
    base_snapshot_id: str,
) -> dict[str, object]:
    # Tool caches were useful while deciding whether the boundary is safe, but
    # they are derived, disposable state and are excluded from the managed
    # snapshot.  Do not duplicate their often enormous path inventory in the
    # durable accepted record.
    entries = [
        entry.to_record() for entry in classification.paths if entry.classification != "tool_cache"
    ]
    return {
        "record_id": f"file-state-{execution_id}",
        "record_kind": "file_state",
        "record_type": "file_state",
        "producer_node_id": node_id,
        "port": "file_state",
        "schema": "FileStateRecord",
        "snapshot_id": snapshot_result.id,
        "base_snapshot_id": base_snapshot_id,
        "verdict": classification.verdict,
        "git": {
            "commit_sha": snapshot_result.commit_sha,
            "tree_sha": snapshot_result.tree_sha,
            "ref": snapshot_result.ref,
            "no_commit_reason": None,
        },
        "paths": entries,
    }


def _cleanup_paths(cleanup_request: dict[str, object]) -> list[str]:
    raw_paths = cleanup_request.get("paths")
    if not isinstance(raw_paths, list):
        return []
    paths: list[str] = []
    for raw_path in cast(list[object], raw_paths):
        if isinstance(raw_path, str) and raw_path:
            paths.append(raw_path)
    return paths


def _cleanup_superseding_record(
    *,
    compromised_record: dict[str, object],
    cleanup_id: str,
    excluded_paths: list[str],
    snapshot_result: SnapshotResult,
) -> dict[str, object]:
    old_record_id = str(compromised_record["record_id"])
    excluded = set(excluded_paths)
    record = dict(compromised_record)
    record["record_id"] = f"{old_record_id}-cleanup"
    record["snapshot_id"] = snapshot_result.id
    record["git"] = {
        "commit_sha": snapshot_result.commit_sha,
        "tree_sha": snapshot_result.tree_sha,
        "ref": snapshot_result.ref,
        "no_commit_reason": None,
    }
    record["supersedes_record_id"] = old_record_id
    record["cleanup_id"] = cleanup_id
    record["cleanup_excluded_paths"] = list(excluded_paths)
    record["compromised"] = False
    record["superseded_pending"] = False
    # New canonical records contain one inventory. Historical records are
    # normalized by FileStateRecord before reaching this path.
    for key in (
        "paths",
        "tracked",
        "untracked",
        "ignored",
        "external",
        "classifications",
        "residue",
        "rejected_paths",
    ):
        value = record.get(key)
        if not isinstance(value, list):
            continue
        retained: list[dict[str, object]] = []
        for entry in cast(list[object], value):
            if not isinstance(entry, dict):
                continue
            typed_entry = dict(cast(dict[str, object], entry))
            if typed_entry.get("path") in excluded:
                continue
            retained.append(typed_entry)
        record[key] = retained
    return record


# How many fields come before the path in a changed, a renamed and an unmerged record.
_FIELDS_BEFORE_PATH = {"1": 8, "2": 9, "u": 10}


def _tracked_status_and_path(line: str) -> tuple[str, str]:
    path_field = _FIELDS_BEFORE_PATH[line[0]]
    fields = line.split(" ", maxsplit=path_field)
    if len(fields) <= path_field:
        raise WorktreeError("malformed git porcelain-v2 record")
    return fields[1], fields[path_field]


@dataclass(frozen=True)
class StoredFile:
    """A file or link as Git holds it, which need not be what is on disk."""

    is_link: bool
    content: bytes


def _changed_left_out_files(
    worktree_path: Path, records: list[tuple[str, str | None]]
) -> dict[str, StoredFile]:
    """Read the changed files that only the index holds.

    A snapshot takes these from the index, so the checks have to as well. No Git
    process runs unless there is such a file.
    """
    found: dict[str, tuple[str, str]] = {}
    for line, _ in records:
        if line[0] not in {"1", "2"}:
            continue
        _, relpath = _tracked_status_and_path(line)
        index_mode, worktree_mode = line.split(" ", 6)[4:6]
        # For a left-out file Git repeats the index's mode as the worktree's. A
        # deleted file has none. Anything else here is a submodule, not content.
        if (
            worktree_mode == index_mode
            and index_mode in _FILE_MODES
            and not os.path.lexists(worktree_path / relpath)
        ):
            found[relpath] = (index_mode, line.split(" ", 8)[7])
    contents = read_blobs(worktree_path, (object_id for _, object_id in found.values()))
    return {
        relpath: StoredFile(is_link=mode == _LINK_MODE, content=contents[object_id])
        for relpath, (mode, object_id) in found.items()
    }


def _porcelain_v2_records(output: str) -> list[tuple[str, str | None]]:
    """Parse NUL-delimited porcelain-v2 records, including rename origins."""
    fields = output.split("\0")
    records: list[tuple[str, str | None]] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if not record:
            continue
        original_path: str | None = None
        if record.startswith("2 "):
            if index >= len(fields):
                raise WorktreeError("malformed git porcelain-v2 rename record")
            original_path = fields[index]
            index += 1
        records.append((record, original_path))
    return records


def path_with_metadata(
    worktree_path: Path,
    relpath: str,
    kind: str,
    policy: FileStatePolicy,
    *,
    status: str | None = None,
) -> FileStatePath:
    normalized = relpath.rstrip("/")
    full_path = worktree_path / normalized
    repo_escape = _repo_escape(worktree_path, normalized, full_path)
    size_bytes: int | None = None
    entropy: float | None = None
    content_hash: str | None = None
    # lstat first: never read/hash a link target merely while collecting
    # boundary metadata. The classifier receives the link escape fact instead.
    is_link = full_path.is_symlink()
    if not is_link and full_path.is_file():
        size_bytes = full_path.stat().st_size
        if secret_name_matches(normalized, policy):
            data = full_path.read_bytes()
            entropy = shannon_entropy(data)
        if declared_external_artifact(normalized, policy):
            content_hash = _sha256_file(full_path)
    return FileStatePath(
        path=normalized,
        kind=cast(FileStatePathKind, kind),
        status=status,
        size_bytes=size_bytes,
        entropy=entropy,
        content_hash=content_hash,
        repo_escape=repo_escape,
        symlink_escape=_symlink_escape(worktree_path, full_path),
    )


def stored_path_with_metadata(
    worktree_path: Path,
    relpath: str,
    policy: FileStatePolicy,
    *,
    status: str,
    stored: StoredFile,
    kind: FileStatePathKind = "tracked",
) -> FileStatePath:
    """Give the classifier what ``path_with_metadata`` would if the file were on disk."""
    full_path = worktree_path / relpath
    repo_escape = _repo_escape(worktree_path, relpath, full_path)
    if stored.is_link:
        target = os.fsdecode(stored.content)
        return FileStatePath(
            path=relpath,
            kind=kind,
            status=status,
            repo_escape=repo_escape,
            symlink_escape=_resolves_outside(worktree_path, full_path.parent / target),
            left_out_content=f"symlink:{target}",
        )
    digest = f"sha256:{hashlib.sha256(stored.content).hexdigest()}"
    return FileStatePath(
        path=relpath,
        kind=kind,
        status=status,
        size_bytes=len(stored.content),
        entropy=(shannon_entropy(stored.content) if secret_name_matches(relpath, policy) else None),
        content_hash=digest if declared_external_artifact(relpath, policy) else None,
        repo_escape=repo_escape,
        left_out_content=f"file:{digest}",
    )


def _status_since_baseline(
    worktree_path: str | Path,
    status: WorktreeStatus,
    baseline: WorktreeFileStateBaseline,
) -> WorktreeStatus:
    current = _status_fingerprints(worktree_path, status)
    unchanged = {
        key for key, fingerprint in current.items() if baseline.fingerprints.get(key) == fingerprint
    }

    def changed(paths: tuple[FileStatePath, ...]) -> tuple[FileStatePath, ...]:
        return tuple(path for path in paths if (path.kind, path.path) not in unchanged)

    baseline_only = set(baseline.fingerprints) - set(current)

    def disappeared(
        kind: FileStatePathKind, paths: tuple[FileStatePath, ...]
    ) -> tuple[FileStatePath, ...]:
        return tuple(
            FileStatePath(path=path.path, kind=kind, status=_disappearance_status(path))
            for path in paths
            if (kind, path.path) in baseline_only
        )

    return WorktreeStatus(
        tracked_modified=(
            *changed(status.tracked_modified),
            *disappeared("tracked", baseline.status.tracked_modified),
        ),
        untracked=(
            *changed(status.untracked),
            *disappeared("untracked", baseline.status.untracked),
        ),
        ignored=(*changed(status.ignored), *disappeared("ignored", baseline.status.ignored)),
    )


def _disappearance_status(path: FileStatePath) -> str:
    if path.kind == "tracked":
        return "renamed_away" if path.status == "renamed_from" else "restored"
    return "deleted"


def _status_fingerprints(
    worktree_path: str | Path,
    status: WorktreeStatus,
) -> dict[tuple[str, str], str]:
    root = Path(worktree_path)
    fingerprints: dict[tuple[str, str], str] = {}
    for path in (*status.tracked_modified, *status.untracked, *status.ignored):
        fingerprints[(path.kind, path.path)] = (
            f"{path.left_out_content}:{path.status or ''}"
            if path.left_out_content is not None
            else _path_fingerprint(root / path.path, path.status)
        )
    return fingerprints


def _path_fingerprint(path: Path, status: str | None) -> str:
    if path.is_symlink():
        return f"symlink:{path.readlink()}:{status or ''}"
    if path.is_file():
        return f"file:{_sha256_file(path)}:{status or ''}"
    if path.exists():
        return f"directory:{status or ''}"
    return f"missing:{status or ''}"


def _paths_with_metadata(
    worktree_path: Path,
    relpath: str,
    kind: FileStatePathKind,
    policy: FileStatePolicy,
    *,
    excluded_roots: tuple[str, ...] = (),
) -> list[FileStatePath]:
    normalized = relpath.rstrip("/")
    if _path_is_within_roots(normalized, excluded_roots):
        return []
    full_path = worktree_path / normalized
    if not full_path.is_dir() or full_path.is_symlink():
        return [path_with_metadata(worktree_path, normalized, kind, policy)]
    # A recognized cache is an opaque boundary. Preserve evidence for the root
    # itself (including a root symlink's escape metadata), but never enumerate,
    # stat, hash, read, or budget any descendant.
    if _is_declared_tool_cache(normalized, kind, policy):
        return [path_with_metadata(worktree_path, normalized, kind, policy)]

    # Git may report an untracked or ignored directory as one status entry. The
    # boundary must classify every file so nested secret-like paths cannot be
    # force-included through a bare directory pathspec.
    paths: list[FileStatePath] = []
    for root, dirs, files in os.walk(full_path, followlinks=False):
        dirs.sort()
        for dirname in list(dirs):
            dir_path = Path(root) / dirname
            relative = dir_path.relative_to(worktree_path).as_posix()
            if _path_is_within_roots(relative, excluded_roots):
                dirs.remove(dirname)
                continue
            if not _is_declared_tool_cache(relative, kind, policy):
                continue
            paths.append(path_with_metadata(worktree_path, relative, kind, policy))
            # Prune before os.walk can observe anything below the cache root.
            dirs.remove(dirname)
        # Symlinked directories appear in `dirs` but are never descended
        # (followlinks=False). Classify the symlink entry itself so a
        # repo-escaping link cannot vanish from the boundary evidence.
        for dirname in list(dirs):
            dir_path = Path(root) / dirname
            if dir_path.is_symlink():
                paths.append(
                    path_with_metadata(
                        worktree_path,
                        dir_path.relative_to(worktree_path).as_posix(),
                        kind,
                        policy,
                    )
                )
        for filename in sorted(files):
            file_path = Path(root) / filename
            relative = file_path.relative_to(worktree_path).as_posix()
            if _path_is_within_roots(relative, excluded_roots):
                continue
            paths.append(
                path_with_metadata(
                    worktree_path,
                    relative,
                    kind,
                    policy,
                )
            )
    return paths


def _path_is_within_roots(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == root or path.startswith(f"{root}/") for root in roots)


def _is_declared_tool_cache(path: str, kind: FileStatePathKind, policy: FileStatePolicy) -> bool:
    declaration = next(
        (
            declaration
            for declaration in policy.declarations
            if declaration.classification == "tool_cache"
            and (declaration.source_kinds is None or kind in declaration.source_kinds)
            and _pattern_matches(path, declaration.pattern)
        ),
        None,
    )
    return declaration is not None or any(
        _pattern_matches(path, pattern) for pattern in policy.tool_cache_patterns
    )


def declared_external_artifact(path: str, policy: FileStatePolicy) -> bool:
    normalized = path.replace("\\", "/").strip("/")
    return any(
        declaration.classification == "external_artifact"
        and (
            _pattern_matches(normalized, declaration.pattern)
            or _pattern_matches(f"{normalized}/", declaration.pattern)
        )
        for declaration in policy.declarations
    )


def _pattern_matches(path: str, pattern: str) -> bool:
    normalized_pattern = pattern.replace("\\", "/").strip("/")
    return (
        fnmatch(path, normalized_pattern)
        or fnmatch(f"{path}/", normalized_pattern)
        or fnmatch(path, normalized_pattern.rstrip("/") + "/**")
    )


def _repo_escape(worktree_path: Path, relpath: str, full_path: Path) -> bool:
    if relpath.startswith("/") or relpath == ".." or relpath.startswith("../") or "/../" in relpath:
        return True
    try:
        full_path.resolve().relative_to(worktree_path.resolve())
    except ValueError:
        return True
    return False


def _symlink_escape(worktree_path: Path, full_path: Path) -> bool:
    return full_path.is_symlink() and _resolves_outside(worktree_path, full_path)


def _resolves_outside(worktree_path: Path, full_path: Path) -> bool:
    try:
        full_path.resolve(strict=False).relative_to(worktree_path.resolve())
    except ValueError:
        return True
    return False


def shannon_entropy(data: bytes) -> float:
    if not data:
        return 0.0
    counts = {byte: data.count(byte) for byte in set(data)}
    length = len(data)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def _run_git(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"}
    }
    # A ref that replaces HEAD's tree would otherwise make an edit look committed.
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        result = subprocess.run(
            git_command(cwd, *args, executable=_git_executable()),
            close_fds=False,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        raise WorktreeError(f"Failed to run git {' '.join(args)}: {exc}") from exc
    if result.returncode != 0:
        raise WorktreeError(f"git {' '.join(args)} failed: {result.stderr}")
    return result


def _git_executable() -> str:
    git = shutil.which("git")
    if git is None:
        raise WorktreeError("git executable not found")
    return git
