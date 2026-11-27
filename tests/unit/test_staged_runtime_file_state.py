"""Sealed runtime captures retain legacy identities and exact execution authority."""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
from typing import Any

import pytest
from pydantic import TypeAdapter

from orchestrator.graph import (
    CandidateInspection,
    CandidateInspectionEntry,
    DecisionSubmissionEnvelope,
    FileStateRecord,
    RunnerBoundaryEntry,
    INSPECTION_KEY,
    WORK_RESULT_SCHEMA_ID,
    WorkResult,
    callback_payload_identity,
    candidate_inspection_digest,
    canonical_callback_payload_bytes,
    canonical_decision_answer_hash,
)
from orchestrator.graph_runtime.completion import _validated_runtime_file_state
from tests.unit.test_graph_decisions import _decision_envelope


def _record() -> dict[str, Any]:
    contents = b"single-ok\n"
    oid = hashlib.sha1(b"blob 10\0" + contents).hexdigest()
    inspection = CandidateInspection(
        file_state_record_id="file-state-execution-1",
        snapshot_id="staged-snapshot",
        commit_sha="a" * 40,
        tree_sha="b" * 40,
        snapshot_ref="refs/orchestrator/staged",
        eligible_path_count=1,
        excluded_path_count=0,
        omitted_path_count=0,
        entries=(
            CandidateInspectionEntry(
                path="single.txt",
                file_type="file",
                mode="100644",
                blob_oid=oid,
                size_bytes=len(contents),
                bytes_base64=base64.b64encode(contents).decode("ascii"),
                utf8_valid=True,
                utf8_text=contents.decode("utf-8"),
                content_complete=True,
            ),
        ),
    ).model_dump(mode="json")
    return {
        "record_id": "file-state-execution-1",
        "record_kind": "file_state",
        "record_type": "file_state",
        "producer_node_id": "worker-1",
        "port": "file_state",
        "schema": "FileStateRecord",
        "snapshot_id": "staged-snapshot",
        "base_snapshot_id": "baseline-snapshot",
        "verdict": "captured",
        "git": {
            "commit_sha": "a" * 40,
            "tree_sha": "b" * 40,
            "ref": "refs/orchestrator/staged",
            "no_commit_reason": None,
            "diff_summary": {
                INSPECTION_KEY: inspection,
                INSPECTION_KEY + "_sha256": candidate_inspection_digest(inspection),
            },
        },
        "paths": [
            {
                "path": "single.txt",
                "source": "untracked",
                "status": "modified",
                "classification": "unknown_untracked",
            }
        ],
    }


def _validate(
    record: FileStateRecord | None, boundary_entries: tuple[RunnerBoundaryEntry, ...] = ()
) -> FileStateRecord | None:
    return _validated_runtime_file_state(
        record,
        execution_id="execution-1",
        node_id="worker-1",
        base_snapshot_id="baseline-snapshot",
        snapshot_id="staged-snapshot",
        snapshot_ref="refs/orchestrator/staged",
        commit_sha="a" * 40,
        tree_sha="b" * 40,
        boundary_entries=boundary_entries,
    )


def test_historical_envelope_keeps_original_payload_bytes_hash_and_size() -> None:
    historical = _decision_envelope()
    expected_bytes = canonical_callback_payload_bytes(historical)
    expected_identity = callback_payload_identity(historical)
    parsed = DecisionSubmissionEnvelope.model_validate(historical)
    assert parsed.runtime_file_state is None
    dumped = parsed.model_dump(mode="json", by_alias=True)
    assert "runtime_file_state" not in dumped
    assert canonical_callback_payload_bytes(dumped) == expected_bytes
    assert callback_payload_identity(dumped) == expected_identity
    assert _validate(None) is None


def test_work_result_envelope_seals_exact_server_capture_and_validates_it() -> None:
    payload = deepcopy(_decision_envelope())
    payload["request"]["answer_schema_id"] = WORK_RESULT_SCHEMA_ID
    payload["answer"] = {"decision": {"status": "ready", "summary": "Ready for review."}}
    payload["answer_sha256"] = canonical_decision_answer_hash(payload["answer"])
    payload["runtime_file_state"] = _record()
    parsed = DecisionSubmissionEnvelope.model_validate(payload)
    dumped = parsed.model_dump(mode="json", by_alias=True)
    assert dumped == payload
    assert _validate(parsed.runtime_file_state) == parsed.runtime_file_state
    changed = deepcopy(dumped)
    changed["runtime_file_state"]["git"]["diff_summary"][INSPECTION_KEY + "_sha256"] = "wrong"
    assert callback_payload_identity(changed) != callback_payload_identity(dumped)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("record_id", "file-state-another-execution"),
        ("producer_node_id", "another-worker"),
        ("snapshot_id", "another-snapshot"),
        ("base_snapshot_id", "another-base"),
        ("port", "another-port"),
        ("schema", "AnotherSchema"),
        ("record_type", "candidate"),
        ("verdict", "rejected"),
        ("graph_position", 30),
        ("position", 30),
        ("acceptance_identity", "previously-accepted"),
    ],
)
def test_runtime_capture_rejects_foreign_record_authority(field: str, value: object) -> None:
    payload = _record()
    payload[field] = value
    with pytest.raises(
        ValueError, match="witnessed execution authority|record_type must be file_state"
    ):
        _validate(FileStateRecord.model_validate(payload))


@pytest.mark.parametrize("field", ["commit_sha", "tree_sha", "ref"])
def test_runtime_capture_rejects_foreign_staged_git_identity(field: str) -> None:
    payload = _record()
    payload["git"][field] = "foreign-identity"
    with pytest.raises(ValueError, match="witnessed execution authority"):
        _validate(FileStateRecord.model_validate(payload))


def test_runtime_capture_rejects_missing_or_forged_inspection() -> None:
    payload = _record()
    payload["git"]["diff_summary"] = None
    with pytest.raises(ValueError, match="no immutable candidate inspection"):
        _validate(FileStateRecord.model_validate(payload))
    payload = _record()
    payload["git"]["diff_summary"][INSPECTION_KEY + "_sha256"] = "wrong"
    with pytest.raises(ValueError, match="inspection digest mismatch"):
        _validate(FileStateRecord.model_validate(payload))


def _staged_record() -> tuple[dict[str, Any], RunnerBoundaryEntry]:
    payload = _record()
    boundary = RunnerBoundaryEntry(
        path="single.txt",
        kind="untracked",
        status="modified",
        file_type="file",
        fingerprint="sha256:" + hashlib.sha256(b"single-ok\n").hexdigest(),
    )
    summary = payload["git"]["diff_summary"]
    inspection = summary[INSPECTION_KEY]
    inspection["coverage"] = "classified_staged_source_paths_only"
    inspection["staged_source_paths"] = [
        {"boundary": boundary.model_dump(mode="json"), "classification": "unknown_untracked"}
    ]
    summary[INSPECTION_KEY + "_sha256"] = candidate_inspection_digest(inspection)
    return payload, boundary


def test_staged_scope_requires_exact_witnessed_manifest_and_bytes() -> None:
    payload, boundary = _staged_record()
    record = FileStateRecord.model_validate(payload)
    assert _validate(record, (boundary,)) == record
    with pytest.raises(ValueError, match="differs from witnessed staged manifest"):
        _validate(record)
    foreign = boundary.model_copy(update={"path": "foreign.txt"})
    with pytest.raises(ValueError, match="differs from witnessed staged manifest"):
        _validate(record, (foreign,))
    changed = boundary.model_copy(update={"fingerprint": "sha256:" + "f" * 64})
    with pytest.raises(ValueError, match="differs from witnessed staged manifest"):
        _validate(record, (changed,))
    inspection = payload["git"]["diff_summary"][INSPECTION_KEY]
    inspection["staged_source_paths"][0]["boundary"]["fingerprint"] = "sha256:" + "f" * 64
    payload["git"]["diff_summary"][INSPECTION_KEY + "_sha256"] = candidate_inspection_digest(
        inspection
    )
    with pytest.raises(ValueError, match="bytes differ from staged manifest fingerprint"):
        _validate(FileStateRecord.model_validate(payload), (changed,))


def test_foreign_and_sensitive_staged_scope_cannot_be_substituted() -> None:
    payload, boundary = _staged_record()
    summary = payload["git"]["diff_summary"]
    inspection = summary[INSPECTION_KEY]
    inspection["entries"][0]["path"] = "foreign.txt"
    inspection["staged_source_paths"][0]["boundary"]["path"] = "foreign.txt"
    summary[INSPECTION_KEY + "_sha256"] = candidate_inspection_digest(inspection)
    with pytest.raises(ValueError, match="differs from witnessed staged manifest"):
        _validate(FileStateRecord.model_validate(payload), (boundary,))
    inspection["entries"][0]["path"] = ".env"
    inspection["staged_source_paths"][0]["boundary"]["path"] = ".env"
    summary[INSPECTION_KEY + "_sha256"] = candidate_inspection_digest(inspection)
    with pytest.raises(ValueError, match="ineligible source path"):
        _validate(FileStateRecord.model_validate(payload), (boundary,))


def test_authored_work_result_cannot_supply_internal_runtime_capture() -> None:
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        TypeAdapter(WorkResult).validate_python(
            {"status": "ready", "summary": "Ready.", "runtime_file_state": _record()}
        )


def test_historical_work_result_envelope_keeps_absent_capture_identity() -> None:
    payload = deepcopy(_decision_envelope())
    payload["request"]["answer_schema_id"] = WORK_RESULT_SCHEMA_ID
    payload["answer"] = {"decision": {"status": "ready", "summary": "Historical ready result."}}
    payload["answer_sha256"] = canonical_decision_answer_hash(payload["answer"])
    parsed = DecisionSubmissionEnvelope.model_validate(payload)
    assert parsed.runtime_file_state is None
    assert parsed.model_dump(mode="json", by_alias=True) == payload
    assert callback_payload_identity(
        parsed.model_dump(mode="json", by_alias=True)
    ) == callback_payload_identity(payload)
