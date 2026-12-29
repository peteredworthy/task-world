"""Bounded immutable Git observations carried by canonical file-state records."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from fnmatch import fnmatch
from pathlib import PurePosixPath
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, model_validator

from orchestrator.graph.file_state import default_file_state_policy, secret_name_matches
from orchestrator.graph.models import FileEntry, FileStateRecord, RunnerBoundaryEntry


MAX_INSPECTION_PATHS = 16
MAX_INSPECTION_BLOB_BYTES = 4096
MAX_INSPECTION_TOTAL_BYTES = 8192
# Content is stored twice over, as base64 and as escaped UTF-8 text, so 8 KiB of
# raw bytes can serialize far larger (control characters escape six-fold).
# Capture also stops before the serialized content passes this many bytes,
# keeping a file-state event inside the 32 KiB envelope.
MAX_INSPECTION_ENCODED_BYTES = 18 * 1024
INSPECTION_KEY = "candidate_inspection"


def inspection_path_is_eligible(entry: FileEntry) -> bool:
    """Never hydrate caches, secrets, external artifacts, or runtime metadata."""
    path = entry.path
    parts = PurePosixPath(path).parts
    if not parts or path.startswith("/") or ".." in parts or "\x00" in path:
        return False
    if parts[0] in {".git", ".orchestrator"}:
        return False
    policy = default_file_state_policy()
    if secret_name_matches(path, policy) or any(
        fnmatch(path, rule) for rule in policy.tool_cache_patterns
    ):
        return False
    return (
        entry.rejected is not True
        and entry.manifest is None
        and entry.classification in {"tracked_change", "declared", "unknown_untracked"}
    )


class CandidateInspectionEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    file_type: Literal["file", "symlink", "submodule", "absent", "unavailable"]
    mode: str | None = Field(default=None, pattern=r"^[0-7]{6}$")
    blob_oid: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    size_bytes: StrictInt | None = Field(default=None, ge=0)
    bytes_base64: str | None = None
    utf8_valid: StrictBool | None = None
    utf8_text: str | None = None
    content_complete: StrictBool = False
    omitted_bytes: StrictInt = Field(default=0, ge=0)
    unavailable_reason: str | None = None

    @model_validator(mode="after")
    def content_matches_immutable_blob(self) -> CandidateInspectionEntry:
        parts = PurePosixPath(self.path).parts
        if self.path.startswith("/") or ".." in parts or "\x00" in self.path:
            raise ValueError("inspection path must be repository-relative")
        expected_type = {
            "100644": "file",
            "100755": "file",
            "120000": "symlink",
            "160000": "submodule",
        }
        if self.file_type in {"file", "symlink", "submodule"} and self.mode is None:
            raise ValueError("inspection file type requires an immutable Git mode")
        if self.mode is not None and expected_type.get(self.mode) != self.file_type:
            raise ValueError("inspection mode and file type disagree")
        if not self.content_complete:
            if any(
                value is not None for value in (self.bytes_base64, self.utf8_valid, self.utf8_text)
            ):
                raise ValueError("unavailable inspection content cannot claim bytes or encoding")
            return self
        if (
            self.file_type not in {"file", "symlink"}
            or self.bytes_base64 is None
            or self.blob_oid is None
        ):
            raise ValueError("complete inspection requires an immutable blob")
        try:
            content = base64.b64decode(self.bytes_base64, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("inspection bytes are invalid base64") from error
        if (
            len(content) > MAX_INSPECTION_BLOB_BYTES
            or self.size_bytes != len(content)
            or self.omitted_bytes
        ):
            raise ValueError("inspection content exceeds its bound or size")
        git_object = b"blob " + str(len(content)).encode("ascii") + b"\0" + content
        digest = (
            hashlib.sha1(git_object).hexdigest()
            if len(self.blob_oid) == 40
            else hashlib.sha256(git_object).hexdigest()
        )
        if digest != self.blob_oid:
            raise ValueError("inspection bytes do not match the immutable Git blob")
        try:
            text = content.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            if self.utf8_valid is not False or self.utf8_text is not None:
                raise ValueError("inspection encoding claim contradicts its bytes")
        else:
            if self.utf8_valid is not True or self.utf8_text != text:
                raise ValueError("inspection UTF-8 text contradicts its bytes")
        return self


class CandidateInspectionPathAuthority(BaseModel):
    """One eligible source path from the same immutable staged manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    boundary: RunnerBoundaryEntry
    classification: Literal["tracked_change", "declared", "unknown_untracked"]

    @model_validator(mode="after")
    def classified_source_is_eligible(self) -> CandidateInspectionPathAuthority:
        if not inspection_path_is_eligible(
            FileEntry(
                path=self.boundary.path,
                source=self.boundary.kind,
                classification=self.classification,
            )
        ):
            raise ValueError("inspection staged scope contains an ineligible source path")
        return self


class CandidateInspection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    availability: Literal["available", "unavailable"] = "available"
    unavailable_reason: str | None = None
    source: Literal["runtime_immutable_git_objects"] = "runtime_immutable_git_objects"
    coverage: Literal[
        "classified_changed_source_paths_only", "classified_staged_source_paths_only"
    ] = "classified_changed_source_paths_only"
    file_state_record_id: str
    snapshot_id: str
    commit_sha: str
    tree_sha: str
    snapshot_ref: str
    eligible_path_count: StrictInt = Field(ge=0)
    excluded_path_count: StrictInt = Field(ge=0)
    omitted_path_count: StrictInt = Field(ge=0)
    entries: tuple[CandidateInspectionEntry, ...] = Field(
        default=(), max_length=MAX_INSPECTION_PATHS
    )
    staged_source_paths: tuple[CandidateInspectionPathAuthority, ...] = Field(
        default=(), max_length=MAX_INSPECTION_PATHS, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def finite_complete_path_accounting(self) -> CandidateInspection:
        if len({entry.path for entry in self.entries}) != len(self.entries):
            raise ValueError("inspection paths must be unique")
        if len(self.entries) + self.omitted_path_count != self.eligible_path_count:
            raise ValueError("inspection path accounting is incomplete")
        if (
            sum(entry.size_bytes or 0 for entry in self.entries if entry.content_complete)
            > MAX_INSPECTION_TOTAL_BYTES
        ):
            raise ValueError("inspection total content exceeds its bound")
        if self.coverage == "classified_changed_source_paths_only":
            if self.staged_source_paths:
                raise ValueError("phase-delta inspection cannot claim a staged source scope")
            return self
        authorities = {item.boundary.path: item.boundary for item in self.staged_source_paths}
        if len(authorities) != len(self.staged_source_paths) or set(authorities) != {
            entry.path for entry in self.entries
        }:
            raise ValueError("inspection staged source scope does not match inspected paths")
        for entry in self.entries:
            authority = authorities[entry.path]
            # A boundary has no type for a submodule, and lists it as missing.
            no_file = entry.file_type in {"absent", "submodule"}
            expected_type = "missing" if no_file else entry.file_type
            if expected_type != authority.file_type:
                raise ValueError("inspection staged source file type differs from its manifest")
            if entry.content_complete:
                content = base64.b64decode(entry.bytes_base64 or "", validate=True)
                if authority.fingerprint != "sha256:" + hashlib.sha256(content).hexdigest():
                    raise ValueError("inspection bytes differ from staged manifest fingerprint")
        return self


def candidate_inspection_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def validate_candidate_inspection_scope(
    inspection: CandidateInspection, boundary_entries: tuple[RunnerBoundaryEntry, ...]
) -> None:
    """Bind supplemental read scope to the witnessed current staged manifest."""
    if inspection.coverage != "classified_staged_source_paths_only":
        return
    manifest = {entry.path: entry for entry in boundary_entries}
    if any(
        manifest.get(item.boundary.path) != item.boundary for item in inspection.staged_source_paths
    ):
        raise ValueError("candidate inspection source differs from witnessed staged manifest")


def candidate_inspection_from_file_state(record: FileStateRecord) -> CandidateInspection | None:
    """Validate frozen observations using only canonical record authority."""
    summary = record.git.diff_summary if record.git is not None else None
    if not summary or INSPECTION_KEY not in summary:
        return None
    payload = summary[INSPECTION_KEY]
    if not isinstance(payload, dict):
        raise ValueError("canonical candidate inspection payload is not an object")
    typed_payload = cast(dict[str, Any], payload)
    if summary.get(INSPECTION_KEY + "_sha256") != candidate_inspection_digest(typed_payload):
        raise ValueError("canonical candidate inspection digest mismatch")
    inspection = CandidateInspection.model_validate(typed_payload)
    if (
        record.git is None
        or inspection.file_state_record_id != record.record_id
        or inspection.snapshot_id != record.snapshot_id
        or inspection.commit_sha != record.git.commit_sha
        or inspection.tree_sha != record.git.tree_sha
        or inspection.snapshot_ref != record.git.ref
    ):
        raise ValueError("canonical candidate inspection has mismatched snapshot authority")
    if inspection.coverage == "classified_changed_source_paths_only":
        eligible = {entry.path for entry in record.paths if inspection_path_is_eligible(entry)}
        if inspection.eligible_path_count != len(eligible) or any(
            entry.path not in eligible for entry in inspection.entries
        ):
            raise ValueError(
                "canonical candidate inspection contains an ineligible or foreign path"
            )
    return inspection
