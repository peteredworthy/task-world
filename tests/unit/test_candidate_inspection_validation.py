"""Tampered canonical inspection claims fail without a candidate checkout."""

import base64
from copy import deepcopy
import hashlib

import pytest

from orchestrator.graph import (
    FileStateRecord,
    candidate_inspection_digest,
    candidate_inspection_from_file_state,
)


def _payload():
    content = b"exact\n"
    oid = hashlib.sha1(b"blob 6\0" + content).hexdigest()
    facts = {
        "version": 1,
        "availability": "available",
        "source": "runtime_immutable_git_objects",
        "coverage": "classified_changed_source_paths_only",
        "file_state_record_id": "fs",
        "snapshot_id": "snapshot",
        "commit_sha": "a" * 40,
        "tree_sha": "b" * 40,
        "snapshot_ref": "refs/snapshots/one",
        "eligible_path_count": 1,
        "excluded_path_count": 0,
        "omitted_path_count": 0,
        "entries": [
            {
                "path": "output.txt",
                "file_type": "file",
                "mode": "100644",
                "blob_oid": oid,
                "size_bytes": len(content),
                "bytes_base64": base64.b64encode(content).decode(),
                "utf8_valid": True,
                "utf8_text": content.decode(),
                "content_complete": True,
                "omitted_bytes": 0,
                "unavailable_reason": None,
            }
        ],
    }
    return {
        "record_id": "fs",
        "record_kind": "file_state",
        "record_type": "file_state",
        "snapshot_id": "snapshot",
        "base_snapshot_id": "base",
        "git": {
            "commit_sha": "a" * 40,
            "tree_sha": "b" * 40,
            "ref": "refs/snapshots/one",
            "diff_summary": {
                "candidate_inspection": facts,
                "candidate_inspection_sha256": candidate_inspection_digest(facts),
            },
        },
        "paths": [{"path": "output.txt", "source": "untracked", "classification": "declared"}],
    }


@pytest.mark.parametrize("mutation", ["bytes", "tree", "path", "digest", "encoding", "mode"])
def test_forged_canonical_inspection_does_not_become_proof(mutation: str) -> None:
    payload = deepcopy(_payload())
    summary = payload["git"]["diff_summary"]
    facts = summary["candidate_inspection"]
    entry = facts["entries"][0]
    if mutation == "bytes":
        entry.update(bytes_base64=base64.b64encode(b"false\n").decode(), utf8_text="false\n")
    elif mutation == "tree":
        facts["tree_sha"] = "c" * 40
    elif mutation == "path":
        entry["path"] = ".env"
    elif mutation == "encoding":
        entry["utf8_valid"] = False
    elif mutation == "mode":
        entry["file_type"] = "symlink"
    summary["candidate_inspection_sha256"] = (
        candidate_inspection_digest(facts) if mutation != "digest" else "sha256:" + "0" * 64
    )
    with pytest.raises(ValueError):
        candidate_inspection_from_file_state(FileStateRecord.model_validate(payload))


def test_canonical_inspection_survives_plain_json_roundtrip_without_io() -> None:
    original = FileStateRecord.model_validate(_payload())
    restored = FileStateRecord.model_validate_json(original.model_dump_json())
    facts = candidate_inspection_from_file_state(restored)
    assert facts is not None and facts.entries[0].utf8_text == "exact\n"
