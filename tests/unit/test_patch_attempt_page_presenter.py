"""How one stored page of graph patch attempts is bounded for the operator API."""

from hashlib import sha256
from typing import Any

from orchestrator.api import present_graph_patch_attempts
from orchestrator.graph_runtime import GraphPatchAttemptPage


def _present(
    proposal: dict[str, Any], *facts: tuple[str, dict[str, Any]], created: tuple[int, int] = (0, 0)
) -> Any:
    """The one attempt a page holding ``proposal`` and its later ``facts`` presents."""
    stored = [("output_record_accepted", {"value": proposal}), *facts]
    page = GraphPatchAttemptPage(
        proposals=({"patch_id": "patch-1", "position": 7},),
        facts_by_patch_id={
            "patch-1": tuple(
                {
                    "event_type": event_type,
                    "event_id": f"event-{index}",
                    "position": 7 + index,
                    "payload": payload,
                }
                for index, (event_type, payload) in enumerate(stored)
            )
        },
        creation_counts_by_patch_id={"patch-1": created},
        has_more=False,
        orphan_fact_count=0,
        capped_fact_count=0,
        partial=False,
    )
    response = present_graph_patch_attempts("run-1", page, current_graph_position=20, limit=5)
    assert response.next_position is None
    (attempt,) = response.attempts
    return attempt


def test_small_attempts_are_presented_whole() -> None:
    operation = {"op": "create_node", "node": {"node_id": "n1", "tags": ["a", 1, True, None]}}
    accepted = _present(
        {
            "proposed_by_node_id": "planner",
            "base_graph_position": 6,
            "ops": [operation],
            "requirements": ["R1"],
            "evidence": [{"record_id": "r1"}],
            "reasons": ["needed"],
        },
        ("node_created", {"node_id": "n1"}),
        ("edge_created", {"edge_id": "e1"}),
        ("graph_patch_accepted", {"patch_id": "patch-1"}),
        created=(1, 1),
    )
    assert (accepted.patch_id, accepted.status) == ("patch-1", "accepted")
    assert (accepted.proposed_by_node_id, accepted.base_graph_position) == ("planner", 6)
    assert (accepted.accepted_event_id, accepted.accepted_position) == ("event-3", 10)
    assert accepted.operations == [operation]
    assert accepted.requirements == ["R1"]
    assert accepted.evidence == [{"record_id": "r1"}]
    assert accepted.reasons == ["needed"]
    assert (accepted.created_node_ids, accepted.created_edge_ids) == (["n1"], ["e1"])
    assert not accepted.payload_truncated

    rejected = _present(
        {"ops": []},
        (
            "graph_patch_rejected",
            {
                "reason": "stale base",
                "read_set_diff": {"nodes": ["n1"]},
                "conflicting_node_id": "n9",
            },
        ),
    )
    assert (rejected.status, rejected.rejection_reason) == ("rejected", "stale base")
    assert (rejected.rejected_event_id, rejected.rejected_position) == ("event-1", 8)
    assert rejected.reasons == ["stale base"]
    assert rejected.read_set_diff == {"nodes": ["n1"]}
    assert rejected.diagnostics == {"conflicting_node_id": "n9"}
    assert _present({}).status == "proposed"
    assert _present({}, ("graph_patch_superseded", {})).status == "superseded"


def test_long_lists_keep_their_totals() -> None:
    attempt = _present(
        {
            "ops": [{"op": "noop"}] * 80,
            "requirements": [f"R{index}" for index in range(70)],
            "evidence": ["e"] * 60,
            "reasons": ["r"] * 90,
        },
        ("graph_patch_rejected", {"reason": "last"}),
        *[("node_created", {"node_id": f"n{index}"}) for index in range(60)],
        created=(60, 0),
    )
    assert (attempt.operations_total, attempt.operations_truncated) == (80, True)
    assert (attempt.requirements_total, attempt.requirements_truncated) == (70, True)
    assert (attempt.evidence_total, attempt.evidence_truncated) == (60, True)
    assert (attempt.reasons_total, attempt.reasons_truncated) == (91, True)
    assert (attempt.created_node_ids_total, attempt.created_node_ids_truncated) == (60, True)
    kept = len(attempt.created_node_ids)
    assert 0 < kept < 60
    assert attempt.created_node_ids == [f"n{index}" for index in range(kept)]


def test_cut_identifiers_stay_recognisable_by_length_and_digest() -> None:
    long = "x" * 5_000
    digest = sha256(long.encode()).hexdigest()
    attempt = _present(
        {
            "proposed_by_node_id": long,
            "ops": [{"op": "retire", "node_id": long, "note": "y" * 5_000}],
        }
    )
    assert attempt.proposed_by_node_id_truncated
    assert (attempt.proposed_by_node_id_original_chars, attempt.proposed_by_node_id_sha256) == (
        5_000,
        digest,
    )
    (operation,) = attempt.operations
    assert long.startswith(operation["node_id"])
    assert len(operation["node_id"]) < 5_000
    assert len(operation["note"]) < 5_000
    # Only the identifier needs a digest; the note is prose.
    (cut,) = attempt.nested_identifier_truncations
    assert (cut.path, cut.original_chars, cut.sha256) == ("operations.0.node_id", 5_000, digest)
    assert attempt.text_truncated
    assert attempt.payload_truncated


def test_oversized_attempts_are_cut_to_a_bounded_payload() -> None:
    nested: dict[str, Any] = {"leaf": "deep"}
    for _ in range(30):
        nested = {"next": nested}
    attempt = _present(
        {
            "ops": [
                {"op": "nest", "node": nested},
                {"op": "wide", "node": {f"k{index}": index for index in range(300)}},
                {"op": "list", "items": list(range(300))},
                {"op": "key", "k" * 1_000: 1},
                *[{"op": "text", "body": "z" * 3_900}] * 20,
            ]
        }
    )
    assert attempt.payload_truncated
    assert {"max_depth", "mapping_entries", "sequence_items", "mapping_key_chars"} <= set(
        attempt.payload_truncation_reasons
    )
    assert "payload_budget" in attempt.payload_truncation_reasons
    assert "deep" not in attempt.model_dump_json()
    assert len(attempt.model_dump_json()) < 40_000

    keys = {f"{index}-{'k' * 190}": 1 for index in range(50)}
    many_keys = _present({"ops": [{"op": "keys", "node": keys}] * 20})
    assert many_keys.payload_truncated
    assert len(many_keys.model_dump_json()) < 40_000
