"""Public query-boundary behavior."""

from cProfile import Profile
from datetime import UTC, datetime
from copy import deepcopy
import pytest
from pydantic import ValidationError

from orchestrator import graph as graph_api
from orchestrator.graph import (
    Actor,
    AuthorityRequestRecord,
    GraphProjection,
    OutputRecord,
    output_record_payload_view,
    output_record_payloads_view,
    ActorKind,
    EventEnvelope,
    accepted_output_records_by_node_port_view,
    build_projection,
    completion_decision_passed,
    initial_projection,
    input_bindings_view,
    edges_view,
    node_states_view,
    projection_to_checkpoint,
    reduce_event,
    output_records_by_node_port_view,
    run_state,
    task_region_snapshot_authority_view,
    task_states_view,
    task_verification_authority_view,
    validate_edge_payload,
)
from tests.unit.graph_test_utils import canonical_event_payload
from tests.unit.graph_projection_behavior_cases import behavior_cases, case_projection, fold_events


def test_lifecycle_queries_preserve_missing_and_default_values() -> None:
    projection = initial_projection()

    assert run_state(projection) is None
    assert completion_decision_passed(projection) is False


def test_lifecycle_queries_read_active_and_completed_event_projections() -> None:
    active = build_projection((_event("active", "run_lifecycle_changed", _lifecycle("active")),))
    completed = build_projection(
        (
            _event("active", "run_lifecycle_changed", _lifecycle("active")),
            _event(
                "decision",
                "output_record_accepted",
                {
                    "record_id": "decision-1",
                    "record_type": "completion_decision",
                    "producer_node_id": "gate-final",
                    "port": "completion_decision",
                    "value": {"status": "passed"},
                },
            ),
            _event("completed", "run_lifecycle_changed", _lifecycle("completed")),
        )
    )

    assert run_state(active) == "active"
    assert run_state(completed) == "completed"
    assert completion_decision_passed(completed) is True


@pytest.mark.parametrize(
    "case",
    tuple(case for case in behavior_cases() if case.mutate_query_result is not None),
    ids=lambda case: case.event_type,
)
def test_matrix_public_query_results_cannot_mutate_projection_storage(case) -> None:
    _, projection = case_projection(case)
    checkpoint = deepcopy(projection_to_checkpoint(projection))
    original = case.query(projection)
    original_copy = deepcopy(original)

    assert case.mutate_query_result is not None
    case.mutate_query_result(original)

    assert projection_to_checkpoint(projection) == checkpoint
    assert case.query(projection) == original_copy
    case.assert_outcome(fold_events(case.prefix), projection)


@pytest.mark.parametrize(
    "case",
    tuple(case for case in behavior_cases() if case.frozen_query_result_target is not None),
    ids=lambda case: case.event_type,
)
def test_matrix_frozen_public_query_results_reject_field_assignment(case) -> None:
    _, projection = case_projection(case)
    checkpoint = deepcopy(projection_to_checkpoint(projection))
    original = case.query(projection)
    original_copy = deepcopy(original)

    assert case.frozen_query_result_target is not None
    model, field = case.frozen_query_result_target(original)
    with pytest.raises((ValidationError, AttributeError, TypeError)):
        setattr(model, field, getattr(model, field))

    assert projection_to_checkpoint(projection) == checkpoint
    assert case.query(projection) == original_copy


def test_output_record_view_thaws_projected_verification_evidence_for_event_transport() -> None:
    projection = build_projection(
        (
            _query_event(
                1,
                "node_created",
                {"node_id": "verifier-serialization", "kind": "verifier", "state": "ready"},
            ),
            _query_event(
                2,
                "output_record_accepted",
                {
                    "record_id": "verification-serialization",
                    "record_kind": "verification",
                    "record_type": "verification_report",
                    "producer_node_id": "verifier-serialization",
                    "port": "verification_report",
                    "schema": "VerificationReport",
                    "candidate_id": "candidate-serialization",
                    "outcome": "failed",
                    "value": {"outcome": "failed", "grades": []},
                    "evidence": {"nested": {"record_ids": ["candidate-serialization"]}},
                },
            ),
        )
    )

    record = output_records_by_node_port_view(projection)["verifier-serialization"][
        "verification_report"
    ][0]
    payload = record.model_dump(mode="json")
    event = EventEnvelope(
        event_id="verification-transport",
        run_id="query-run",
        position=3,
        event_type="output_record_accepted",
        schema_version=1,
        actor=Actor(kind=ActorKind.SYSTEM, id="system"),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=payload,
    )

    assert payload["evidence"] == {"nested": {"record_ids": ["candidate-serialization"]}}
    assert '"evidence"' in event.model_dump_json()


def test_accepted_output_record_view_hides_file_state_acceptance_identity() -> None:
    projection = build_projection(
        (
            _query_event(
                1,
                "node_created",
                {"node_id": "worker-file-state", "kind": "worker", "state": "ready"},
            ),
            _query_event(
                2,
                "file_state_accepted",
                {
                    "record_id": "file-state-serialization",
                    "record_kind": "file_state",
                    "record_type": "file_state",
                    "producer_node_id": "worker-file-state",
                    "snapshot_id": "snapshot-file-state",
                    "base_snapshot_id": "base-file-state",
                    "git": {
                        "commit_sha": "commit-file-state",
                        "tree_sha": "tree-file-state",
                        "ref": "refs/orchestrator/snapshots/snapshot-file-state",
                    },
                },
            ),
        )
    )

    record = accepted_output_records_by_node_port_view(projection)["worker-file-state"][
        "file_state"
    ][0]["payload"]

    assert "acceptance_identity" not in record.model_dump(mode="json")


def test_task_region_snapshot_authority_preserves_rejected_and_advances_only_passed() -> None:
    events = (
        _query_event(
            1,
            "node_created",
            {
                "node_id": "worker-snapshots",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-snapshots",
            },
        ),
        _query_event(
            2,
            "node_created",
            {
                "node_id": "verifier-snapshots",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "region-snapshots",
            },
        ),
        *_candidate_snapshot_events(3, "one", "failed"),
        *_candidate_snapshot_events(7, "two", "passed"),
    )

    rejected_only = task_region_snapshot_authority_view(build_projection(events[:6]))[
        "region-snapshots"
    ]
    authority = task_region_snapshot_authority_view(build_projection(events))["region-snapshots"]

    assert rejected_only.accepted_snapshot is None
    assert rejected_only.current_candidate_snapshot is not None
    assert rejected_only.current_candidate_snapshot.snapshot_id == "snapshot-one"
    assert [item.snapshot_id for item in rejected_only.rejected_snapshots] == ["snapshot-one"]
    assert authority.accepted_snapshot is not None
    assert authority.accepted_snapshot.snapshot_id == "snapshot-two"
    assert authority.accepted_snapshot.file_state_record_id == "file-state-two"
    assert authority.accepted_snapshot.verification_record_id == "verification-two"
    assert [item.snapshot_id for item in authority.rejected_snapshots] == ["snapshot-one"]


def _candidate_snapshot_events(
    position: int, suffix: str, outcome: str
) -> tuple[EventEnvelope, ...]:
    candidate_id = f"candidate-{suffix}"
    verification_id = f"verification-{suffix}"
    return (
        _query_event(
            position,
            "file_state_accepted",
            {
                "record_id": f"file-state-{suffix}",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "worker-snapshots",
                "snapshot_id": f"snapshot-{suffix}",
                "base_snapshot_id": "run-baseline" if suffix == "one" else "snapshot-one",
                "task_region_id": "region-snapshots",
                "candidate_id": candidate_id,
            },
        ),
        _query_event(
            position + 1,
            "output_record_accepted",
            {
                "record_id": candidate_id,
                "record_kind": "output",
                "record_type": "candidate",
                "producer_node_id": "worker-snapshots",
                "port": "candidate",
                "schema": "ImplementationCandidate",
                "candidate_id": candidate_id,
                "task_region_id": "region-snapshots",
                "attempt_number": 1,
                "file_state_record_ids": [f"file-state-{suffix}"],
                "value": {
                    "summary": suffix,
                    "file_state_record_ids": [f"file-state-{suffix}"],
                },
            },
        ),
        _query_event(
            position + 2,
            "output_record_accepted",
            {
                "record_id": verification_id,
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "verifier-snapshots",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": candidate_id,
                "task_region_id": "region-snapshots",
                "outcome": outcome,
                "value": {"outcome": outcome, "grades": []},
            },
        ),
        _query_event(
            position + 3,
            f"verification_{outcome}",
            {
                "node_id": "verifier-snapshots",
                "verifier_node_id": "verifier-snapshots",
                "candidate_id": candidate_id,
                "task_region_id": "region-snapshots",
                "record_id": verification_id,
                "outcome": outcome,
                "value": {"outcome": outcome, "grades": []},
            },
        ),
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("audit_outcome", ["passed", "failed"])
@pytest.mark.parametrize("unit_mode", [False, True], ids=["legacy", "task-unit"])
@pytest.mark.parametrize("audit_region", [None, "region-snapshots"], ids=["run", "same-region"])
def test_final_audit_cannot_replace_task_verification_authority(
    audit_outcome: str, unit_mode: bool, audit_region: str | None
) -> None:
    """Run-wide audit cites a candidate without re-deciding its task snapshot."""
    before = [
        _query_event(
            1,
            "node_created",
            {
                "node_id": "worker-snapshots",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-snapshots",
            },
        ),
        _query_event(
            2,
            "node_created",
            {
                "node_id": "verifier-snapshots",
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "region-snapshots",
            },
        ),
    ]
    if unit_mode:
        before.append(
            _query_event(
                3,
                "task_unit_declared",
                {
                    "unit_id": "region-snapshots",
                    "task_region_id": "region-snapshots",
                    "worker_node_id": "worker-snapshots",
                    "evaluator_node_ids": ["verifier-snapshots"],
                    "candidate_id_prefix": "candidate-",
                    "revision_budget": 2,
                    "crash_budget": 2,
                },
            )
        )
    suffix = "1" if unit_mode else "one"
    before.extend(_candidate_snapshot_events(len(before) + 1, suffix, "passed"))
    verification_position = len(before)
    if unit_mode:
        before.append(
            _query_event(
                len(before) + 1,
                "task_unit_closed",
                {
                    "unit_id": "region-snapshots",
                    "accepted_candidate_id": "candidate-1",
                    "revision": 1,
                },
            )
        )
    candidate_id = f"candidate-{suffix}"
    audit_position = len(before) + 1
    after = (
        _query_event(
            audit_position,
            "node_created",
            {
                "node_id": "final-audit",
                "kind": "verifier",
                "state": "completed",
                "semantic_stage": "final_audit",
                "task_region_id": audit_region,
            },
        ),
        _query_event(
            audit_position + 1,
            "output_record_accepted",
            {
                "record_id": "verification-final-audit",
                "record_kind": "verification",
                "record_type": "verification_report",
                "producer_node_id": "final-audit",
                "port": "verification_report",
                "schema": "VerificationReport",
                "candidate_id": candidate_id,
                "task_region_id": audit_region,
                "outcome": audit_outcome,
                "value": {"outcome": audit_outcome, "grades": []},
            },
        ),
        _query_event(
            audit_position + 2,
            f"verification_{audit_outcome}",
            {
                "node_id": "final-audit",
                "verifier_node_id": "final-audit",
                "candidate_id": candidate_id,
                "task_region_id": audit_region,
                "record_id": "verification-final-audit",
                "outcome": audit_outcome,
                "value": {"outcome": audit_outcome, "grades": []},
            },
        ),
    )
    original = build_projection(before)
    audited = build_projection(before + list(after))
    expected = task_region_snapshot_authority_view(original)["region-snapshots"]
    actual = task_region_snapshot_authority_view(audited)["region-snapshots"]
    assert expected.accepted_snapshot is not None
    assert expected.accepted_snapshot.verification_record_id == f"verification-{suffix}"
    assert expected.accepted_snapshot.position == verification_position
    assert actual == expected
    assert task_states_view(original)["region-snapshots"] == "accepted"
    assert task_states_view(audited)["region-snapshots"] == "accepted"
    assert all(
        node_states_view(audited)[node_id] == node_states_view(original)[node_id] == "completed"
        for node_id in ("worker-snapshots", "verifier-snapshots")
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("candidate_port", ["candidate_under_test", "candidate"])
def test_legacy_verifier_without_region_retains_exact_bound_candidate_authority(
    candidate_port: str,
) -> None:
    """Historical verifier events can identify their task through an exact binding."""
    snapshot, candidate, report, verdict = _candidate_snapshot_events(3, "one", "passed")
    report = report.model_copy(
        update={
            "position": 7,
            "payload": {
                key: value for key, value in report.payload.items() if key != "task_region_id"
            },
        }
    )
    verdict = verdict.model_copy(
        update={
            "position": 8,
            "payload": {
                key: value for key, value in verdict.payload.items() if key != "task_region_id"
            },
        }
    )
    events = [
        _query_event(
            1,
            "node_created",
            {
                "node_id": "worker-snapshots",
                "kind": "worker",
                "state": "completed",
                "task_region_id": "region-snapshots",
            },
        ),
        _query_event(
            2,
            "node_created",
            {"node_id": "verifier-snapshots", "kind": "verifier", "state": "completed"},
        ),
        snapshot,
        candidate,
        _query_event(
            5,
            "edge_created",
            {
                "edge_id": "candidate-to-legacy-verifier",
                "from_node_id": "worker-snapshots",
                "from_port": "candidate",
                "to_node_id": "verifier-snapshots",
                "to_port": candidate_port,
                "binding_policy": "rebind_on_superseding",
            },
        ),
        _query_event(
            6,
            "input_bound",
            {
                "edge_id": "candidate-to-legacy-verifier",
                "to_node_id": "verifier-snapshots",
                "to_port": candidate_port,
                "record_ids": ["candidate-one"],
                "bound_at_position": 6,
            },
        ),
        report,
        verdict,
    ]
    assert (
        validate_edge_payload(
            events[4].payload,
            source_kind="worker",
            source_role=None,
            target_kind="verifier",
            target_role=None,
        )
        is None
    )
    projection = build_projection(events)
    authority = task_region_snapshot_authority_view(projection)["region-snapshots"]
    assert authority.accepted_snapshot is not None
    assert authority.accepted_snapshot.verification_record_id == "verification-one"
    assert authority.accepted_snapshot.position == 8
    assert task_states_view(projection)["region-snapshots"] == "accepted"
    # This rebinding is a synthetic historical replay, not a current producer
    # claim: current CandidateRecord outputs cannot carry supersedes_record_id.
    second_snapshot, second_candidate, _, _ = _candidate_snapshot_events(9, "two", "passed")
    rebound = build_projection(
        [
            *events,
            second_snapshot,
            second_candidate,
            _query_event(
                11,
                "input_bound",
                {
                    "edge_id": "candidate-to-legacy-verifier",
                    "to_node_id": "verifier-snapshots",
                    "to_port": candidate_port,
                    "record_ids": ["candidate-two"],
                    "bound_at_position": 11,
                    "supersedes_record_id": "candidate-one",
                },
            ),
            _query_event(
                12, "node_created", {"node_id": "observer", "kind": "context", "state": "completed"}
            ),
        ]
    )
    assert input_bindings_view(rebound)["verifier-snapshots"][candidate_port].record_ids == [
        "candidate-two"
    ]
    authority = task_region_snapshot_authority_view(rebound)["region-snapshots"]
    assert authority.accepted_snapshot is not None
    assert authority.accepted_snapshot.verification_record_id == "verification-one"
    assert authority.current_candidate_snapshot is not None
    assert authority.current_candidate_snapshot.candidate_id == "candidate-two"
    assert authority.current_candidate_snapshot.verification_outcome is None


def _event(event_id: str, event_type: str, payload: dict[str, object]) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        run_id="run-1",
        position={"active": 0, "decision": 1, "completed": 2}[event_id],
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.SYSTEM, id="system"),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=canonical_event_payload(event_type, payload),
    )


def _lifecycle(to_state: str) -> dict[str, object]:
    return {
        "command_type": "run_lifecycle",
        "from_state": "queued" if to_state == "active" else "active",
        "to_state": to_state,
        "trigger": "test",
    }


def _query_event(position: int, event_type: str, payload: dict[str, object]) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"query-{position}",
        run_id="query-run",
        position=position,
        event_type=event_type,
        schema_version=1,
        actor=Actor(kind=ActorKind.SYSTEM, id="system"),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=canonical_event_payload(event_type, payload),
    )


@pytest.mark.parametrize("old_node", ["a-old", "z-old"])
@pytest.mark.parametrize("old_outcome", ["passed", "failed"])
@pytest.mark.parametrize("current_reports", [0, 1, 2])
@pytest.mark.parametrize("semantic", [False, True])
@pytest.mark.parametrize("candidate_type", ["candidate", "fanout_named", "fanout_unnamed"])
def test_verification_authority_uses_current_candidate_and_exposes_ambiguity(
    old_node: str, old_outcome: str, current_reports: int, semantic: bool, candidate_type: str
) -> None:
    events = []

    def add(kind: str, payload: dict[str, object]) -> None:
        if kind == "output_record_accepted":
            payload["graph_position"] = len(events) + 1
        events.append(_query_event(len(events) + 1, kind, payload))

    for node, candidate, outcome in [
        (old_node, "old-candidate", old_outcome),
        ("current", "current-candidate", "failed"),
    ]:
        add(
            "node_created",
            {
                "node_id": node,
                "kind": "verifier",
                "state": "completed",
                "task_region_id": "S/T",
                "attempt_number": 2,
            },
        )
        add(
            "output_record_accepted",
            {
                "record_id": candidate,
                "record_kind": "output",
                "record_type": "candidate" if candidate_type == "candidate" else "fan_out_inputs",
                "producer_node_id": node,
                "port": "candidate",
                "schema": "ImplementationCandidate"
                if candidate_type == "candidate"
                else "FanOutInputs",
                **({"candidate_id": candidate} if candidate_type != "fanout_unnamed" else {}),
                "task_region_id": "S/T",
                "attempt_number": 2,
                "value": {"summary": candidate},
            },
        )
        for index in range(1 if candidate == "old-candidate" else current_reports):
            add(
                "output_record_accepted",
                {
                    "record_id": f"{candidate}-report-{index}",
                    "record_kind": "verification",
                    "record_type": "verification_report",
                    "producer_node_id": node,
                    "port": "verification_report",
                    "schema": "VerificationReport",
                    "candidate_id": candidate,
                    "outcome": outcome,
                    "value": {"outcome": outcome, "grades": []},
                },
            )
    if semantic and current_reports:
        add(
            "verification_failed",
            {
                "verifier_node_id": "current",
                "candidate_id": "current-candidate",
                "task_region_id": "S/T",
                "record_id": f"current-candidate-report-{current_reports - 1}",
                "value": {"outcome": "failed"},
            },
        )
    projection = build_projection(events)
    authority = task_verification_authority_view(projection)["S/T"]
    assert authority.candidate_id == "current-candidate"
    resolved = current_reports == 1 or (semantic and current_reports > 0)
    assert authority.ambiguous == (current_reports > 1 and not semantic)
    assert authority.report_id == (
        f"current-candidate-report-{current_reports - 1}" if resolved else None
    )
    assert authority.node_id == ("current" if resolved else None)
    assert task_verification_authority_view(projection)["S/T"] == authority


def _record_lookup_projection(record_count: int) -> GraphProjection:
    events = []
    for index in range(record_count):
        events.append(
            _query_event(
                len(events) + 1,
                "output_record_accepted",
                {
                    "record_id": f"lookup-{index}",
                    "record_kind": "output",
                    "record_type": "fan_out_inputs",
                    "producer_node_id": "lookup-producer",
                    "port": "fan_out_inputs",
                    "schema": "FanOutInputs",
                    "value": {"nested": {"items": ["original"]}},
                },
            )
        )
    events.append(
        _query_event(
            len(events) + 1,
            "file_state_accepted",
            {
                "record_id": "lookup-file-state",
                "record_kind": "file_state",
                "record_type": "file_state",
                "producer_node_id": "lookup-producer",
                "snapshot_id": "lookup-snapshot",
                "base_snapshot_id": "lookup-base",
                "git": {"commit_sha": "lookup-commit", "tree_sha": "lookup-tree"},
            },
        )
    )
    return build_projection(events)


def test_single_output_record_lookup_preserves_payload_and_independent_mutability() -> None:
    projection = _record_lookup_projection(3)
    checkpoint = projection_to_checkpoint(projection)
    expected = output_record_payloads_view(projection)["lookup-0"]
    record = output_record_payload_view(projection, "lookup-0")
    assert isinstance(record, OutputRecord)
    assert record.model_dump(mode="json", by_alias=True) == expected.model_dump(
        mode="json", by_alias=True
    )
    assert record == expected
    record.value["nested"]["items"].append("changed")
    fresh = output_record_payload_view(projection, "lookup-0")
    assert fresh == expected
    assert projection_to_checkpoint(projection) == checkpoint
    assert output_record_payload_view(projection, "missing") is None
    assert output_record_payload_view(projection, "lookup-file-state") is None


def test_single_output_record_lookup_work_does_not_grow_with_unrelated_records() -> None:
    small = _record_lookup_projection(1)
    large = _record_lookup_projection(100)
    call_counts = []
    for projection in (small, large):
        profiler = Profile()
        profiler.enable()
        record = output_record_payload_view(projection, "lookup-0")
        profiler.disable()
        assert record is not None
        call_counts.append(sum(entry.callcount for entry in profiler.getstats()))
    assert call_counts[1] <= call_counts[0] * 1.1


def test_single_output_record_lookup_preserves_typed_nested_mutability() -> None:
    projection = build_projection(
        (
            _query_event(
                1,
                "output_record_accepted",
                {
                    "record_id": "None",
                    "record_kind": "graph_record",
                    "record_type": "authority_request_record",
                    "producer_node_id": "lookup-gate",
                    "port": "authority_request_record",
                    "schema": "AuthorityRequest",
                    "value": {
                        "requested_authority": ["graph_write"],
                        "target_node_id": "lookup-gate",
                        "reason": "approve write",
                    },
                },
            ),
        )
    )
    checkpoint = projection_to_checkpoint(projection)
    expected = output_record_payloads_view(projection)["None"]
    record = output_record_payload_view(projection, "None")
    assert isinstance(record, AuthorityRequestRecord)
    assert isinstance(record.value.requested_authority, list)
    assert record == expected
    record.value.requested_authority.append("admin")
    record.value.reason = "changed"
    assert output_record_payload_view(projection, "None") == expected
    assert projection_to_checkpoint(projection) == checkpoint


def _mixed_record_projection(unrelated_count: int) -> GraphProjection:
    projection = _record_lookup_projection(unrelated_count)
    return reduce_event(
        projection,
        _query_event(
            unrelated_count + 10,
            "output_record_accepted",
            {
                "record_id": "selected-authority",
                "record_kind": "graph_record",
                "record_type": "authority_request_record",
                "producer_node_id": "lookup-gate",
                "port": "authority_request_record",
                "schema": "AuthorityRequest",
                "value": {
                    "requested_authority": ["graph_write"],
                    "target_node_id": "lookup-gate",
                    "reason": "approve write",
                },
            },
        ),
    )


def test_filtered_output_records_preserve_order_and_independent_mutability() -> None:
    query = getattr(graph_api, "output_record_payloads_by_type_view", None)
    assert callable(query)
    projection = _mixed_record_projection(3)
    checkpoint = projection_to_checkpoint(projection)
    all_records = output_record_payloads_view(projection)
    selected = query(projection, (AuthorityRequestRecord, OutputRecord))
    expected = {
        key: record
        for key, record in all_records.items()
        if isinstance(record, (AuthorityRequestRecord, OutputRecord))
    }
    assert list(selected) == list(expected)
    assert selected == expected
    selected["selected-authority"].value.requested_authority.append("admin")
    assert query(projection, (AuthorityRequestRecord,)) == {
        "selected-authority": expected["selected-authority"]
    }
    assert query(projection, ()) == {}
    assert projection_to_checkpoint(projection) == checkpoint


def test_filtered_output_records_do_not_thaw_unrelated_types() -> None:
    query = getattr(graph_api, "output_record_payloads_by_type_view", None)
    assert callable(query)
    thaw_counts = []
    for projection in (_mixed_record_projection(1), _mixed_record_projection(100)):
        profiler = Profile()
        profiler.enable()
        result = query(projection, (AuthorityRequestRecord,))
        profiler.disable()
        assert list(result) == ["selected-authority"]
        thaw_counts.append(
            sum(
                entry.callcount
                for entry in profiler.getstats()
                if getattr(entry.code, "co_name", None) == "_thaw_canonical_model"
            )
        )
    assert thaw_counts[0] > 0
    assert thaw_counts[1] == thaw_counts[0]


def _binding_and_edge_projection(unrelated_count: int) -> GraphProjection:
    events = []
    for index in range(unrelated_count + 1):
        node_id = f"target-{index}"
        edge_id = f"edge-{index}"
        events.append(
            _query_event(
                len(events) + 1,
                "edge_created",
                {
                    "edge_id": edge_id,
                    "from_node_id": "source",
                    "from_port": "candidate",
                    "to_node_id": node_id,
                    "to_port": "candidate",
                    "metadata": {"tags": ["original"]},
                },
            )
        )
        events.append(
            _query_event(
                len(events) + 1,
                "input_bound",
                {
                    "edge_id": edge_id,
                    "to_node_id": node_id,
                    "to_port": "candidate",
                    "record_ids": [f"record-{index}"],
                    "bound_at_position": len(events) + 1,
                },
            )
        )
    return build_projection(events)


def test_single_node_binding_and_edge_queries_are_detached_and_bounded() -> None:
    binding_query = getattr(graph_api, "input_bindings_for_node_view", None)
    edge_query = getattr(graph_api, "edge_by_id", None)
    assert callable(binding_query) and callable(edge_query)
    small = _binding_and_edge_projection(0)
    large = _binding_and_edge_projection(100)
    checkpoint = projection_to_checkpoint(large)
    expected_binding = input_bindings_view(large)["target-0"]
    expected_edge = edges_view(large)["edge-0"]
    binding = binding_query(large, "target-0")
    edge = edge_query(large, "edge-0")
    assert binding == expected_binding
    assert edge == expected_edge
    assert binding_query(large, "missing") == {}
    assert edge_query(large, "missing") is None
    binding["candidate"].record_ids.append("changed")
    edge.metadata["tags"].append("changed")
    assert binding_query(large, "target-0") == expected_binding
    assert edge_query(large, "edge-0") == expected_edge
    assert projection_to_checkpoint(large) == checkpoint

    for query, key in ((binding_query, "target-0"), (edge_query, "edge-0")):
        call_counts = []
        for projection in (small, large):
            profiler = Profile()
            profiler.enable()
            assert query(projection, key) is not None
            profiler.disable()
            call_counts.append(sum(entry.callcount for entry in profiler.getstats()))
        assert call_counts[1] <= call_counts[0] * 1.1
