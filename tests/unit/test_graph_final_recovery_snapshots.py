"""Run-wide recovery must use authenticated evidence for an accepted unit tree."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

import pytest

from orchestrator.graph import (
    Actor,
    ActorKind,
    EventEnvelope,
    FakeClock,
    GraphCommandContext,
    ScheduleTickCommand,
    SequentialIdGenerator,
    apply_command,
    build_projection,
    resolve_node_base_snapshot,
    task_region_snapshot_authority_view,
    task_units_view,
)
from tests.unit.graph_test_utils import canonical_event_payload


def _event(position: int, kind: str, payload: dict[str, Any]) -> EventEnvelope:
    return EventEnvelope(
        event_id=f"event-{position}",
        run_id="recovery-run",
        position=position,
        event_type=kind,
        schema_version=1,
        actor=Actor(kind=ActorKind.SYSTEM, id="system"),
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        payload=canonical_event_payload(kind, payload),
    )


def _events(trigger: str) -> list[EventEnvelope]:
    events: list[EventEnvelope] = []

    def add(event_type: str, **payload: Any) -> None:
        events.append(_event(len(events) + 1, event_type, payload))

    for node_id, kind, stage in [
        ("builder", "worker", "effectful_batch"),
        ("unit-verifier", "verifier", "effectful_batch"),
        ("audit", "verifier", "final_audit"),
        ("final-check", "check", "final_acceptance"),
    ]:
        add(
            "node_created",
            node_id=node_id,
            kind=kind,
            state="completed",
            semantic_stage=stage,
            task_region_id="unit" if node_id in {"builder", "unit-verifier"} else "final",
            declared_batch_id="batch",
        )
    add(
        "task_unit_declared",
        unit_id="unit",
        task_region_id="unit",
        worker_node_id="builder",
        evaluator_node_ids=["unit-verifier"],
        candidate_id_prefix="candidate-",
        revision_budget=2,
        crash_budget=2,
    )
    add(
        "file_state_accepted",
        record_id="file-state-1",
        record_kind="file_state",
        record_type="file_state",
        producer_node_id="builder",
        snapshot_id="snapshot-1",
        candidate_id="candidate-1",
        task_region_id="unit",
    )
    add(
        "output_record_accepted",
        record_id="candidate-record-1",
        record_kind="output",
        record_type="candidate",
        producer_node_id="builder",
        port="candidate",
        schema="ImplementationCandidate",
        candidate_id="candidate-1",
        task_region_id="unit",
        attempt_number=1,
        file_state_record_id="file-state-1",
        file_state_record_ids=["file-state-1"],
        value={"summary": "work", "file_state_record_ids": ["file-state-1"]},
    )
    add(
        "output_record_accepted",
        record_id="unit-report",
        record_kind="verification",
        record_type="verification_report",
        producer_node_id="unit-verifier",
        port="verification_report",
        schema="VerificationReport",
        candidate_id="candidate-1",
        candidate_record_id="candidate-record-1",
        candidate_record_ids=["candidate-record-1"],
        file_state_record_ids=["file-state-1"],
        evaluated_record_ids=["candidate-record-1", "file-state-1"],
        task_region_id="unit",
        outcome="passed",
        value={"outcome": "passed", "grades": []},
    )
    add(
        "verification_passed",
        node_id="unit-verifier",
        verifier_node_id="unit-verifier",
        candidate_id="candidate-1",
        task_region_id="unit",
        record_id="unit-report",
        outcome="passed",
        value={"outcome": "passed", "grades": []},
    )
    add("task_unit_closed", unit_id="unit", accepted_candidate_id="candidate-1", revision=1)
    add(
        "input_bound",
        to_node_id="final-check",
        to_port="verification_report_batch_1",
        record_ids=["unit-report"],
    )
    add(
        "output_record_accepted",
        record_id="audit-report",
        record_kind="verification",
        record_type="verification_report",
        producer_node_id="audit",
        port="verification_report",
        schema="VerificationReport",
        candidate_id="candidate-1",
        candidate_record_id="candidate-record-1",
        candidate_record_ids=["candidate-record-1"],
        file_state_record_ids=["file-state-1"],
        evaluated_record_ids=["candidate-record-1", "file-state-1"],
        outcome="failed",
        value={"outcome": "failed", "grades": []},
    )
    add(
        "verification_failed",
        node_id="audit",
        verifier_node_id="audit",
        candidate_id="candidate-1",
        record_id="audit-report",
        outcome="failed",
        value={"outcome": "failed", "grades": []},
    )
    add(
        "output_record_accepted",
        record_id="final-check-result",
        record_kind="output",
        record_type="check_result",
        producer_node_id="final-check",
        port="check_result",
        schema="CheckResult",
        candidate_id="candidate-1",
        candidate_record_id="candidate-record-1",
        candidate_record_ids=["candidate-record-1"],
        file_state_record_ids=["file-state-1"],
        verification_report_record_ids=["unit-report"],
        evaluated_record_ids=["unit-report", "candidate-record-1", "file-state-1"],
        task_region_id="final",
        attempt_number=1,
        value={"status": "passed" if trigger == "failed_final_audit" else "failed"},
    )
    report_id = "audit-report" if trigger == "failed_final_audit" else "unit-report"
    report_node = "audit" if trigger == "failed_final_audit" else "unit-verifier"
    add(
        "node_created",
        node_id="corrective",
        kind="worker",
        role="fixer",
        state="ready",
        semantic_stage="corrective_work",
        task_region_id="correction",
        declared_batch_id="batch",
        base_snapshot_selection="rejected_candidate",
        base_snapshot_candidate_id="candidate-1",
        failed_candidate_id="candidate-1",
        failed_verification_record_id=report_id,
        correction_trigger=trigger,
        recovery_reason="failed_verification",
        recovery_of_node_id=report_node,
        recovery_of_record_id=report_id,
        evidence_check_record_ids=["final-check-result"],
        failed_check_record_ids=([] if trigger == "failed_final_audit" else ["final-check-result"]),
    )
    add(
        "input_bound",
        to_node_id="corrective",
        to_port="verification_report",
        record_ids=[report_id],
    )
    add(
        "input_bound",
        to_node_id="corrective",
        to_port="check_result",
        record_ids=["final-check-result"],
    )
    return events


@pytest.mark.graph_qualification
@pytest.mark.parametrize("trigger", ["failed_final_audit", "failed_final_acceptance"])
def test_run_wide_correction_uses_audited_accepted_unit_snapshot(trigger: str) -> None:
    projection = build_projection(_events(trigger))
    unit = task_units_view(projection)["unit"].unit
    authority = task_region_snapshot_authority_view(projection)["unit"]
    assert unit.status == "closed"
    assert authority.accepted_snapshot is not None
    assert authority.accepted_snapshot.snapshot_id == "snapshot-1"
    assert not authority.rejected_snapshots

    assert resolve_node_base_snapshot(projection, ScheduleTickCommand(), "corrective") == (
        "snapshot-1",
        "",
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("trigger", ["failed_final_audit", "failed_final_acceptance"])
def test_run_wide_correction_uses_legacy_accepted_snapshot(trigger: str) -> None:
    events = [
        event
        for event in _events(trigger)
        if event.event_type not in {"task_unit_declared", "task_unit_closed"}
    ]
    projection = build_projection(events)
    assert not task_units_view(projection)
    authority = task_region_snapshot_authority_view(projection)["unit"]
    assert authority.accepted_snapshot is not None
    assert not authority.rejected_snapshots
    assert resolve_node_base_snapshot(projection, ScheduleTickCommand(), "corrective") == (
        "snapshot-1",
        "",
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("trigger", ["failed_final_audit", "failed_final_acceptance"])
@pytest.mark.parametrize("compromised", [False, True])
def test_schedule_grants_only_an_authenticated_safe_recovery_snapshot(
    trigger: str, compromised: bool
) -> None:
    events = _events(trigger)
    if compromised:
        events = _mutate_event(
            events, "file_state_accepted", "record_id", "file-state-1", compromised=True
        )
    events.insert(0, _event(0, "run_lifecycle_changed", {"to_state": "active"}))
    projection = build_projection(events)
    output = apply_command(
        projection,
        events,
        "schedule_tick",
        {"max_grants": 1},
        GraphCommandContext(run_id="recovery-run", current_graph_position=events[-1].position),
        FakeClock(),
        SequentialIdGenerator(),
    )
    grants = [event for event in output if event.event_type == "lease_granted"]
    if compromised:
        assert not grants
        assert any(
            event.event_type == "node_deferred"
            and event.payload.get("reason") == "missing_rejected_candidate_snapshot:candidate-1"
            for event in output
        )
    else:
        assert len(grants) == 1
        assert grants[0].payload["node_id"] == "corrective"
        assert grants[0].payload["base_snapshot_id"] == "snapshot-1"
    assert task_units_view(projection)["unit"].unit.status == "closed"


def _mutate_event(
    events: list[EventEnvelope], event_type: str, field: str, expected: str, **changes: Any
) -> list[EventEnvelope]:
    result = []
    found = False
    for event in events:
        if event.event_type == event_type and event.payload.get(field) == expected:
            payload = deepcopy(event.payload)
            payload.update(changes)
            result.append(event.model_copy(update={"payload": payload}))
            found = True
        else:
            result.append(event)
    assert found
    return result


def _without_units(events: list[EventEnvelope], legacy: bool) -> list[EventEnvelope]:
    if not legacy:
        return events
    return [
        event
        for event in events
        if event.event_type not in {"task_unit_declared", "task_unit_closed"}
    ]


@pytest.mark.graph_qualification
@pytest.mark.parametrize("trigger", ["failed_final_audit", "failed_final_acceptance"])
@pytest.mark.parametrize("check_reference", ["logical", "record"])
def test_stamped_run_wide_correction_accepts_the_cited_candidate_record_id(
    trigger: str, check_reference: str
) -> None:
    """The verifier and failed check can cite the exact record instead of its logical ID."""
    events = _events(trigger)
    report_id = "audit-report" if trigger == "failed_final_audit" else "unit-report"
    event_type = "verification_failed" if trigger == "failed_final_audit" else "verification_passed"
    events = _mutate_event(
        events, "output_record_accepted", "record_id", report_id, candidate_id="candidate-record-1"
    )
    events = _mutate_event(
        events, event_type, "record_id", report_id, candidate_id="candidate-record-1"
    )
    events = _mutate_event(
        events,
        "node_created",
        "node_id",
        "corrective",
        failed_candidate_id="candidate-record-1",
        base_snapshot_candidate_id="candidate-record-1",
    )
    if check_reference == "record":
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "final-check-result",
            candidate_id="candidate-record-1",
        )

    assert resolve_node_base_snapshot(
        build_projection(events), ScheduleTickCommand(), "corrective"
    ) == ("snapshot-1", "")


@pytest.mark.graph_qualification
@pytest.mark.parametrize("trigger", ["failed_final_audit", "failed_final_acceptance"])
@pytest.mark.parametrize("legacy", [False, True], ids=["unit", "legacy"])
@pytest.mark.parametrize(
    "case",
    [
        "unstamped_record",
        "unstamped_producer",
        "wrong_trigger",
        "unbound_report",
        "foreign_report_candidate",
        "missing_candidate_citation",
        "foreign_candidate_record",
        "candidate_not_evaluated",
        "missing_file_citation",
        "file_not_evaluated",
        "foreign_file_owner",
        "compromised_file",
        "pending_cleanup",
    ],
)
def test_run_wide_correction_rejects_unproven_accepted_snapshots(
    trigger: str, case: str, legacy: bool
) -> None:
    events = _without_units(_events(trigger), legacy)
    report_id = "audit-report" if trigger == "failed_final_audit" else "unit-report"
    if case == "unstamped_record":
        events = _mutate_event(
            events, "node_created", "node_id", "corrective", recovery_of_record_id="foreign"
        )
    elif case == "unstamped_producer":
        events = _mutate_event(
            events, "node_created", "node_id", "corrective", recovery_of_node_id="foreign"
        )
    elif case == "wrong_trigger":
        events = _mutate_event(
            events, "node_created", "node_id", "corrective", correction_trigger="failed_batch"
        )
    elif case == "unbound_report":
        events = [
            e
            for e in events
            if not (
                e.event_type == "input_bound" and e.payload.get("to_port") == "verification_report"
            )
        ]
    elif case == "foreign_report_candidate":
        events = _mutate_event(
            events, "output_record_accepted", "record_id", report_id, candidate_id="candidate-other"
        )
    elif case == "missing_candidate_citation":
        events = _mutate_event(
            events, "output_record_accepted", "record_id", report_id, candidate_record_ids=[]
        )
    elif case == "foreign_candidate_record":
        events = _mutate_event(
            events, "output_record_accepted", "record_id", report_id, candidate_record_id="foreign"
        )
    elif case == "candidate_not_evaluated":
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            report_id,
            evaluated_record_ids=["file-state-1"],
        )
    elif case == "missing_file_citation":
        events = _mutate_event(
            events, "output_record_accepted", "record_id", report_id, file_state_record_ids=[]
        )
    elif case == "file_not_evaluated":
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            report_id,
            evaluated_record_ids=["candidate-record-1"],
        )
    elif case == "foreign_file_owner":
        events = _mutate_event(
            events, "file_state_accepted", "record_id", "file-state-1", producer_node_id="foreign"
        )
    elif case == "compromised_file":
        events = _mutate_event(
            events, "file_state_accepted", "record_id", "file-state-1", compromised=True
        )
    elif case == "pending_cleanup":
        events = _mutate_event(
            events, "file_state_accepted", "record_id", "file-state-1", superseded_pending=True
        )
    projection = build_projection(events)
    assert resolve_node_base_snapshot(projection, ScheduleTickCommand(), "corrective") == (
        None,
        "missing_rejected_candidate_snapshot:candidate-1",
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("legacy", [False, True], ids=["unit", "legacy"])
@pytest.mark.parametrize(
    "case",
    [
        "wrong_stage",
        "passed_check",
        "unbound_check",
        "unbound_check_report",
        "foreign_candidate",
        "foreign_candidate_record",
        "foreign_scalar_candidate_record",
        "foreign_file",
        "missing_report_citation",
        "missing_candidate_citation",
        "missing_file_citation",
    ],
)
def test_final_acceptance_recovery_requires_its_exact_failed_check(case: str, legacy: bool) -> None:
    events = _without_units(_events("failed_final_acceptance"), legacy)
    if case == "wrong_stage":
        events = _mutate_event(
            events, "node_created", "node_id", "final-check", semantic_stage="effectful_batch"
        )
    elif case == "passed_check":
        original = next(
            e.payload["value"] for e in events if e.payload.get("record_id") == "final-check-result"
        )
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "final-check-result",
            value={**original, "status": "passed"},
        )
    elif case == "unbound_check":
        events = [
            e
            for e in events
            if not (e.event_type == "input_bound" and e.payload.get("to_port") == "check_result")
        ]
    elif case == "unbound_check_report":
        events = [
            e
            for e in events
            if not (
                e.event_type == "input_bound"
                and e.payload.get("to_port") == "verification_report_batch_1"
            )
        ]
    elif case == "foreign_candidate":
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "final-check-result",
            candidate_id="foreign",
        )
    elif case == "foreign_candidate_record":
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "final-check-result",
            candidate_record_ids=["foreign"],
        )
    elif case == "foreign_scalar_candidate_record":
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "final-check-result",
            candidate_record_id="foreign",
        )
    elif case == "foreign_file":
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "final-check-result",
            file_state_record_ids=["foreign"],
        )
    else:
        evaluated = {
            "missing_report_citation": ["candidate-record-1", "file-state-1"],
            "missing_candidate_citation": ["unit-report", "file-state-1"],
            "missing_file_citation": ["unit-report", "candidate-record-1"],
        }[case]
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "final-check-result",
            evaluated_record_ids=evaluated,
        )

    assert resolve_node_base_snapshot(
        build_projection(events), ScheduleTickCommand(), "corrective"
    ) == (
        None,
        "missing_rejected_candidate_snapshot:candidate-1",
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("case", ["foreign_verifier", "missing_pass_receipt"])
@pytest.mark.parametrize("legacy", [False, True], ids=["unit", "legacy"])
def test_final_acceptance_recovery_requires_unit_verifier_pass_receipt(
    case: str, legacy: bool
) -> None:
    events = _without_units(_events("failed_final_acceptance"), legacy)
    if case == "foreign_verifier":
        events = _mutate_event(
            events, "output_record_accepted", "record_id", "unit-report", producer_node_id="audit"
        )
        events = _mutate_event(
            events,
            "verification_passed",
            "record_id",
            "unit-report",
            node_id="audit",
            verifier_node_id="audit",
        )
        events = _mutate_event(
            events, "node_created", "node_id", "corrective", recovery_of_node_id="audit"
        )
    else:
        events = [event for event in events if event.event_type != "verification_passed"]
    assert resolve_node_base_snapshot(
        build_projection(events), ScheduleTickCommand(), "corrective"
    ) == (None, "missing_rejected_candidate_snapshot:candidate-1")


def _insert_before_record(
    events: list[EventEnvelope], before_id: str, event_type: str, payload: dict[str, Any]
) -> list[EventEnvelope]:
    index = next(
        index for index, event in enumerate(events) if event.payload.get("record_id") == before_id
    )
    result = list(events)
    result.insert(index, _event(0, event_type, payload))
    return [
        event.model_copy(update={"event_id": f"event-{position}", "position": position})
        for position, event in enumerate(result, 1)
    ]


@pytest.mark.graph_qualification
@pytest.mark.parametrize("ambiguous", [False, True], ids=["different-batch", "duplicate-candidate"])
@pytest.mark.parametrize("legacy", [False, True], ids=["unit", "legacy"])
def test_final_audit_selects_exact_candidate_from_multiple_citations(
    ambiguous: bool, legacy: bool
) -> None:
    events = _without_units(_events("failed_final_audit"), legacy)
    candidate_event = next(e for e in events if e.payload.get("record_id") == "candidate-record-1")
    other = deepcopy(candidate_event.payload)
    other.update(
        record_id="candidate-record-other",
        candidate_id="candidate-1" if ambiguous else "candidate-other",
        task_region_id="foreign-unit",
        producer_node_id="foreign-builder",
    )
    events = _insert_before_record(events, "unit-report", "output_record_accepted", other)
    events = _mutate_event(
        events,
        "output_record_accepted",
        "record_id",
        "audit-report",
        candidate_record_ids=["candidate-record-1", "candidate-record-other"],
        evaluated_record_ids=["candidate-record-1", "candidate-record-other", "file-state-1"],
    )
    expected = (
        (None, "missing_rejected_candidate_snapshot:candidate-1")
        if ambiguous
        else ("snapshot-1", "")
    )
    assert (
        resolve_node_base_snapshot(build_projection(events), ScheduleTickCommand(), "corrective")
        == expected
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("trigger", ["failed_final_audit", "failed_final_acceptance"])
@pytest.mark.parametrize("legacy", [False, True], ids=["unit", "legacy"])
def test_run_wide_correction_refuses_ambiguous_snapshot_citations(
    trigger: str, legacy: bool
) -> None:
    events = _without_units(_events(trigger), legacy)
    state_event = next(e for e in events if e.payload.get("record_id") == "file-state-1")
    other = deepcopy(state_event.payload)
    other.update(record_id="file-state-2", snapshot_id="snapshot-2")
    events = _insert_before_record(events, "candidate-record-1", "file_state_accepted", other)
    candidate = next(e for e in events if e.payload.get("record_id") == "candidate-record-1")
    candidate_value = {
        **candidate.payload["value"],
        "file_state_record_ids": ["file-state-1", "file-state-2"],
    }
    events = _mutate_event(
        events,
        "output_record_accepted",
        "record_id",
        "candidate-record-1",
        file_state_record_ids=["file-state-1", "file-state-2"],
        value=candidate_value,
    )
    report_id = "audit-report" if trigger == "failed_final_audit" else "unit-report"
    events = _mutate_event(
        events,
        "output_record_accepted",
        "record_id",
        report_id,
        file_state_record_ids=["file-state-1", "file-state-2"],
        evaluated_record_ids=["candidate-record-1", "file-state-1", "file-state-2"],
    )
    assert resolve_node_base_snapshot(
        build_projection(events), ScheduleTickCommand(), "corrective"
    ) == (
        None,
        "missing_rejected_candidate_snapshot:candidate-1",
    )


@pytest.mark.graph_qualification
@pytest.mark.parametrize("trigger", ["failed_final_audit", "failed_final_acceptance"])
@pytest.mark.parametrize("legacy", [False, True], ids=["unit", "legacy"])
def test_run_wide_correction_refuses_a_stale_earlier_candidate(trigger: str, legacy: bool) -> None:
    events = _without_units(_events(trigger), legacy)
    state = deepcopy(
        next(e.payload for e in events if e.payload.get("record_id") == "file-state-1")
    )
    state.update(record_id="file-state-0", snapshot_id="snapshot-0", candidate_id="candidate-0")
    events = _insert_before_record(events, "file-state-1", "file_state_accepted", state)
    candidate = deepcopy(
        next(e.payload for e in events if e.payload.get("record_id") == "candidate-record-1")
    )
    candidate.update(
        record_id="candidate-record-0",
        candidate_id="candidate-0",
        attempt_number=0,
        file_state_record_id="file-state-0",
        file_state_record_ids=["file-state-0"],
        value={"summary": "old work", "file_state_record_ids": ["file-state-0"]},
    )
    events = _insert_before_record(
        events, "candidate-record-1", "output_record_accepted", candidate
    )
    if trigger == "failed_final_acceptance":
        old_report = deepcopy(
            next(e.payload for e in events if e.payload.get("record_id") == "unit-report")
        )
        old_report.update(
            record_id="old-report",
            candidate_id="candidate-0",
            candidate_record_id="candidate-record-0",
            candidate_record_ids=["candidate-record-0"],
            file_state_record_ids=["file-state-0"],
            evaluated_record_ids=["candidate-record-0", "file-state-0"],
        )
        events = _insert_before_record(events, "unit-report", "output_record_accepted", old_report)
        events = _mutate_event(
            events,
            "node_created",
            "node_id",
            "corrective",
            failed_verification_record_id="old-report",
            recovery_of_record_id="old-report",
        )
        events = _mutate_event(
            events, "input_bound", "to_port", "verification_report", record_ids=["old-report"]
        )
        events = _mutate_event(
            events,
            "input_bound",
            "to_port",
            "verification_report_batch_1",
            record_ids=["old-report"],
        )
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "final-check-result",
            candidate_id="candidate-0",
            candidate_record_id="candidate-record-0",
            candidate_record_ids=["candidate-record-0"],
            file_state_record_ids=["file-state-0"],
            verification_report_record_ids=["old-report"],
            evaluated_record_ids=["old-report", "candidate-record-0", "file-state-0"],
        )
    else:
        events = _mutate_event(
            events,
            "output_record_accepted",
            "record_id",
            "audit-report",
            candidate_id="candidate-0",
            candidate_record_id="candidate-record-0",
            candidate_record_ids=["candidate-record-0"],
            file_state_record_ids=["file-state-0"],
            evaluated_record_ids=["candidate-record-0", "file-state-0"],
        )
        events = _mutate_event(
            events, "verification_failed", "record_id", "audit-report", candidate_id="candidate-0"
        )
    events = _mutate_event(
        events,
        "node_created",
        "node_id",
        "corrective",
        failed_candidate_id="candidate-0",
        base_snapshot_candidate_id="candidate-0",
    )
    projection = build_projection(events)
    current = task_region_snapshot_authority_view(projection)["unit"].current_candidate_snapshot
    assert current is not None and current.candidate_id == "candidate-1"
    assert resolve_node_base_snapshot(projection, ScheduleTickCommand(), "corrective") == (
        None,
        "missing_rejected_candidate_snapshot:candidate-0",
    )
