"""How decision-v1 reviews, repairs, hands over and finally accepts a batch.

Every rule here belongs to the pure graph kernel or the prompt built from it.
`tests/integration/test_graph_decision_unit_product_path.py` finishes one such
run through the API, Git and real commands.
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import replace
import functools
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.graph import (
    CheckCommandBindingError,
    DecisionContractResolutionError,
    EventEnvelope,
    GraphProjection,
    SemanticArtifactRecord,
    TaskUnitValue,
    VerificationJudgmentArtifact,
    build_projection,
    completion_decision_passed,
    file_state_records_view,
    final_audit_predecessor_handoffs,
    input_bindings_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    output_record_payloads_view,
    resolve_verification_decision_context,
    semantic_final_gate_blockers,
    task_region_snapshot_authority_view,
    task_units_view,
)
from orchestrator.graph_runtime import render_graph_node_prompt, summarize_graph_node_prompt
from orchestrator.graph_runtime.dispatch import _execute_check_command
from tests.unit.graph_decision_harness import (
    OUTPUT,
    DecisionRun,
    batch,
    evidence,
    findings,
    section,
    stage,
    standard,
)
from tests.unit.graph_program_harness import Agent, Turn

DRAFT = b"decision-smoke: header\ndecision-smoke: draft\n"
REPAIRED = b"decision-smoke: header\ndecision-smoke: core\n"
REASON = "Probe A17 found the missing core contribution."
REVISIONS = 3
HANDOFFS = "Accepted predecessor handoffs:\n"
PREVIOUS_REVIEW = "Previous review packet:\n"


# -- the delivery: core is repaired once, its dependent api twice ---------------


def inspected(turn: Turn) -> bytes:
    """The candidate bytes delivered to this reviewer."""
    packet = evidence(turn)
    (inspection,) = packet["candidate_inspections"]
    assert [inspection["candidate_record_id"]] == packet["candidate_record_ids"]
    (entry,) = inspection["entries"]
    assert entry["path"] == OUTPUT and entry["content_complete"] and entry["mode"] == "100644"
    return base64.b64decode(entry["bytes_base64"], validate=True)


def write_core(turn: Turn) -> dict[str, Any]:
    turn.files[OUTPUT] = REPAIRED if OUTPUT in turn.files else DRAFT
    return {"decision": {"status": "ready", "summary": "Inspect the core output."}}


def review_core(turn: Turn) -> dict[str, Any]:
    broken = inspected(turn) != REPAIRED
    # Only acceptance fails. The rubric deliberately repeats its text.
    return findings(
        turn,
        lambda item: REASON if broken and item["source_field"] == "acceptance" else None,
    )


def write_api(turn: Turn) -> dict[str, Any]:
    core, api = turn.files[OUTPUT][: len(REPAIRED)], turn.files[OUTPUT][len(REPAIRED) :]
    attempt = int(api.removeprefix(b"draft ") or 0) + 1
    turn.files[OUTPUT] = core + (b"done\n" if attempt == REVISIONS else b"draft %d\n" % attempt)
    return {"decision": {"status": "ready", "summary": "Inspect the API."}}


def review_api(turn: Turn) -> dict[str, Any]:
    line = inspected(turn)[len(REPAIRED) :].decode().strip()
    return findings(
        turn,
        lambda item: (
            f"Replace API {line}"
            if item["source_field"] == "acceptance" and line != "done"
            else None
        ),
    )


def agent() -> Agent:
    core = batch("core", checks=2)
    return standard(
        [
            # Two distinct authored declarations with identical text.
            {**core, "review_points": list(core["acceptance"])},
            batch("api", needs=("core",)),
        ],
        worker_core=write_core,
        verifier_core=review_core,
        worker_api=write_api,
        verifier_api=review_api,
    )


def closed_units(count: int) -> Callable[[DecisionRun], bool]:
    return lambda run: (
        count == sum(facts.unit.status == "closed" for facts in task_units_view(run.state).values())
    )


# Accepted facts are immutable, so tests share each stage of the one delivery.


@functools.cache
def core_delivered() -> DecisionRun:
    return DecisionRun().start().advance(agent(), closed_units(1))


@functools.cache
def api_delivered() -> DecisionRun:
    return core_delivered().fork().advance(agent(), closed_units(2))


@functools.cache
def delivered() -> DecisionRun:
    return (
        api_delivered().fork().advance(agent(), lambda run: completion_decision_passed(run.state))
    )


class Delivery:
    """The accepted facts of one stage, by the names the tests use."""

    def __init__(self, stage: Callable[[], DecisionRun] = delivered) -> None:
        self.run = stage()
        self.state: GraphProjection = self.run.state
        self.records = output_record_payloads_view(self.state)
        self.files = file_state_records_view(self.state)
        self.units: dict[str, TaskUnitValue] = {}
        self.unit_ids: dict[str, str] = {}
        for unit_id, facts in task_units_view(self.state).items():
            node = node_payload_view(self.state, facts.unit.worker_node_id)
            assert node is not None
            self.units[str(node["declared_batch_id"])] = facts.unit
            self.unit_ids[str(node["declared_batch_id"])] = unit_id

    def turns(self, key: str, kind: str) -> list[Turn]:
        return [
            turn
            for turn in self.run.turns
            if turn.kind == kind and turn.context.node_payload.get("declared_batch_id") == key
        ]

    def at(self, name: str) -> Turn:
        (turn,) = [turn for turn in self.run.turns if stage(turn) == name]
        return turn

    def file(self, candidate_id: str) -> Any:
        return self.files[self.records[candidate_id].file_state_record_ids[0]]

    def produced(self, record_type: str, *, candidate: str = "", node: str = "") -> list[Any]:
        return [
            record
            for record in self.records.values()
            if record.record_type == record_type
            and (not candidate or record.candidate_id == candidate)
            and (not node or record.producer_node_id == node)
        ]

    def report(self, candidate: str) -> Any:
        key = candidate.split("-")[1]
        (report,) = self.produced(
            "verification_report", candidate=candidate, node=self.turns(key, "verifier")[0].node
        )
        return report

    def checks(self, candidate: str) -> list[Any]:
        """In declared order. Checks of one batch may be granted in any order."""
        nodes = {turn.node for turn in self.turns(candidate.split("-")[1], "check")}
        return [
            check
            for node in sorted(nodes)
            for check in self.produced("check_result", candidate=candidate, node=node)
        ]

    def judgment(self, candidate: str) -> VerificationJudgmentArtifact:
        record = self.records[self.report(candidate).value.judgment_artifact_record_id]
        assert isinstance(record, SemanticArtifactRecord)
        return VerificationJudgmentArtifact.model_validate(record.value.content)

    def events(self, event_type: str, **payload: Any) -> list[EventEnvelope]:
        return [
            event
            for event in self.run.events
            if event.event_type == event_type
            and all(event.payload.get(key) == value for key, value in payload.items())
        ]


def ids(records: list[Any]) -> list[str]:
    return [record.record_id for record in records]


# -- revision --------------------------------------------------------------------


def test_a_revision_continues_from_the_rejected_bytes_with_the_same_agents() -> None:
    d = Delivery(core_delivered)
    first, second = d.file("candidate-core-1"), d.file("candidate-core-2")
    unit = d.unit_ids["core"]
    (revision,) = d.events("task_revision_opened", unit_id=unit)
    assert revision.payload["base_candidate_id"] == "candidate-core-1"
    assert revision.payload["next_candidate_id"] == "candidate-core-2"
    assert revision.payload["source_record_ids"] == [d.report("candidate-core-1").record_id]
    assert revision.payload["base_snapshot_id"] == first.snapshot_id
    assert second.base_snapshot_id == first.snapshot_id
    workers, reviewers = d.turns("core", "worker"), d.turns("core", "verifier")
    assert [turn.base.get(OUTPUT) for turn in workers] == [None, DRAFT]
    assert workers[1].context.base_snapshot_id == first.snapshot_id
    models = [
        [turn.context.node_payload["runner_model_override"] for turn in turns]
        for turns in (workers, reviewers)
    ]
    assert models == [["gpt-5.6-luna"] * 2, ["gpt-5.6-sol"] * 2]
    for one, two in (workers, reviewers):
        assert (
            one.context.node_payload["reliable_plan_assignment_carrier"]
            == two.context.node_payload["reliable_plan_assignment_carrier"]
        )


# -- review ----------------------------------------------------------------------


def test_each_review_evaluates_only_its_own_candidate_file_state_and_checks() -> None:
    d = Delivery(core_delivered)
    for candidate in ("candidate-core-1", "candidate-core-2"):
        checks = d.checks(candidate)
        assert len(checks) == 2
        assert {check.value.status for check in checks} == {"passed"}
        assert all(check.candidate_record_ids == [candidate] for check in checks)
        assert {candidate, d.file(candidate).record_id, *ids(checks)} <= set(
            d.report(candidate).evaluated_record_ids
        )
    earlier = earlier_core_records(d)
    packet = evidence(d.turns("core", "verifier")[1])
    assert packet["candidate_record_ids"] == ["candidate-core-2"]
    assert earlier.isdisjoint(packet["evidence_aliases"].values())
    assert earlier.isdisjoint(d.report("candidate-core-2").evaluated_record_ids)


def earlier_core_records(d: Delivery) -> set[str]:
    """Every record of the rejected core attempt."""
    report = d.report("candidate-core-1")
    return {
        "candidate-core-1",
        report.record_id,
        report.value.judgment_artifact_record_id,
        d.file("candidate-core-1").record_id,
        *ids(d.checks("candidate-core-1")),
    }


@pytest.mark.parametrize("kind", ["worker", "verifier"])
def test_a_revised_prompt_can_be_rebuilt_from_its_accepted_history(kind: str) -> None:
    d = Delivery(core_delivered)
    turn = d.turns("core", kind)[1]
    (started,) = [
        event
        for event in d.events("node_state_changed", trigger="runtime_start_acknowledged")
        if event.payload["prompt_summary"]["lease"]["execution_id"] == turn.context.execution_id
    ]
    summary = started.payload["prompt_summary"]
    # Never the live projection or a later candidate: only events before the start.
    history = [event for event in d.run.events if event.position <= turn.context.graph_position]
    restored = replace(
        turn.context,
        graph_projection=build_projection(history),
        graph_events=history,
        prepared_execution_json=None,
        prepared_prompt_summary_json=None,
    )
    assert turn.prompt.endswith(render_graph_node_prompt(restored))
    digest = hashlib.sha256(turn.prompt.encode()).hexdigest()
    assert summary["runner_prompt_sha256"] == digest
    assert summarize_graph_node_prompt(restored)["runner_prompt_sha256"] == digest
    judgment = d.report("candidate-core-1").value.judgment_artifact_record_id
    assert summary["revision_feedback"]["judgment_record_ids"] == [judgment]
    if kind == "verifier":
        assert summary["packet_keys"] == [
            "answer_schema",
            "available_choices",
            "bound_evidence",
            "question",
        ]
        assert {"verification_decision_packet", "previous_findings"} <= set(
            summary["prompt_sections"]
        )
        assert "rubric" not in summary["prompt_sections"]
        offered = summary["decision_evidence"]
        assert offered["candidate_record_ids"] == ["candidate-core-2"]
        assert offered["mandatory_check_record_ids"] == ids(d.checks("candidate-core-2"))


def test_a_judgment_grades_identical_text_separately_and_cites_the_exact_candidate() -> None:
    d = Delivery(api_delivered)
    first, second = d.report("candidate-core-1"), d.report("candidate-core-2")
    assert (first.outcome, second.outcome) == ("failed", "passed")
    # Node acceptance grades stay in the judgment, not in the requirement grades.
    assert [(g.requirement_id, g.grade) for g in first.value.grades] == [
        ("dynamic_feature_acceptance", "A")
    ]
    rejected, accepted = d.judgment("candidate-core-1"), d.judgment("candidate-core-2")
    assert [item.source_field for item in rejected.obligations] == [
        "value.text",
        "acceptance",
        "rubric",
    ]
    _requirement, acceptance, rubric = rejected.obligations
    assert rubric.text == acceptance.text and rubric.alias != acceptance.alias
    assert [item.grade for item in rejected.findings] == ["A", "F", "A"]
    assert [item.grade for item in accepted.findings] == ["A", "A", "A"]
    (failure,) = [item for item in rejected.findings if item.grade == "F"]
    assert (failure.obligation, failure.reason) == (acceptance.alias, REASON)
    for judgment, candidate in ((rejected, "candidate-core-1"), (accepted, "candidate-core-2")):
        for item in judgment.findings:
            assert [judgment.evidence_aliases[key] for key in item.evidence] == [candidate]
    assert first.value.judgment_artifact_record_id != second.value.judgment_artifact_record_id
    # The dependent batch declared no separate review points.
    assert [item.source_field for item in d.judgment("candidate-api-3").obligations] == [
        "value.text",
        "acceptance",
    ]


def test_a_dependent_starts_only_from_its_accepted_predecessor() -> None:
    d = Delivery(api_delivered)
    (closed,) = d.events("task_unit_closed", unit_id=d.unit_ids["core"])
    accepted = d.file("candidate-core-2")
    successors = [turn for turn in d.run.turns if stage(turn) == "successor_planning"]
    api = d.turns("api", "worker")[0]
    assert successors[-1].context.base_snapshot_id == accepted.snapshot_id
    assert successors[-1].context.graph_position > closed.position
    assert api.context.base_snapshot_id == accepted.snapshot_id
    assert api.context.graph_position > closed.position


def test_the_worker_and_the_second_reviewer_get_the_same_exact_failure() -> None:
    d = Delivery(api_delivered)
    worker, reviewer = d.turns("core", "worker"), d.turns("core", "verifier")
    review = section(reviewer[1], PREVIOUS_REVIEW)
    assert review["revision"] == {
        "number": 2,
        "of": d.units["core"].revision_budget,
        "previous_candidate_id": "candidate-core-1",
    }
    (prior,) = review["previous_findings"]
    report, judgment = d.report("candidate-core-1"), d.judgment("candidate-core-1")
    assert prior["record_id"] == report.record_id
    assert prior["judgment_record_id"] == report.value.judgment_artifact_record_id
    acceptance = judgment.obligations[1]
    assert acceptance.source_record_or_node_identity == reviewer[0].node
    (failure,) = prior["failing_grades"]
    expected = {
        "source_record_or_node_identity": reviewer[0].node,
        "source_field": "acceptance",
        "index": 0,
        "text": "The core candidate is present.",
        "minimum_grade": "A",
        "grade": "F",
        "reason": REASON,
    }
    assert {key: failure[key] for key in expected} == expected
    contract = section(worker[1], "work_contract: ")
    assert contract["revision"]["previous_candidate_id"] == "candidate-core-1"
    assert contract["revision"]["findings"] == [prior]
    assert REASON not in worker[0].prompt
    for number, turn in enumerate(d.turns("api", "worker")[1:], start=1):
        revision = section(turn, "work_contract: ")["revision"]
        assert revision["previous_candidate_id"] == f"candidate-api-{number}"
        assert f"Replace API draft {number}" in str(revision["findings"])


def test_only_a_repeat_review_is_told_to_test_the_previous_findings_again() -> None:
    d = Delivery(api_delivered)
    told = [turn for turn in d.run.turns if PREVIOUS_REVIEW in turn.prompt]
    assert told == [*d.turns("core", "verifier")[1:], *d.turns("api", "verifier")[1:]]
    for rule in (
        "claims from the last review to re-test",
        "The previous verdict is not.",
        "Drop a prior finding when no current obligation covers it.",
        "Submit only the offered obligations.",
        "resolved, still open, or regressed",
        "Grade the full rubric again",
    ):
        assert rule in told[0].prompt


# -- final audit -------------------------------------------------------------------


def test_the_audit_receives_the_original_handoff_and_each_dependent_revision() -> None:
    d = Delivery()
    audit = d.at("final_audit")
    (handoff,) = section(audit, HANDOFFS)
    assert [handoff] == [
        item.model_dump(mode="json")
        for item in final_audit_predecessor_handoffs(d.state, audit.node)
    ]
    core, checks = d.file("candidate-core-2"), d.checks("candidate-core-2")
    worker = d.turns("api", "worker")[0].node
    leases = d.events("lease_granted", node_id=worker)
    openings = d.events("task_revision_opened", unit_id=d.unit_ids["api"])
    assert (len(leases), len(openings)) == (REVISIONS, REVISIONS - 1)
    assert handoff["predecessor_candidate_record_id"] == "candidate-core-2"
    assert handoff["predecessor_file_state_record_id"] == core.record_id
    assert handoff["predecessor_verification_record_id"] == d.report("candidate-core-2").record_id
    assert handoff["predecessor_check_record_ids"] == ids(checks)
    assert handoff["predecessor_snapshot_id"] == core.snapshot_id
    assert handoff["dependent_candidate_record_id"] == "candidate-api-3"
    last = leases[-1]
    assert handoff["dependent_lease_granted_position"] == last.position
    assert handoff["dependent_lease_base_snapshot_id"] == last.payload["base_snapshot_id"]
    assert (
        handoff["dependent_file_state_base_snapshot_id"]
        == d.file("candidate-api-3").base_snapshot_id
    )
    assert (
        max(check.graph_position for check in checks)
        < handoff["predecessor_verification_passed_position"]
        <= handoff["dependent_input_bound_position"]
        < leases[0].position
    )
    chain = handoff["dependent_lineage"]
    assert len(chain) == REVISIONS
    base = core.snapshot_id
    for number, (lease, hop) in enumerate(zip(leases, chain, strict=True), start=1):
        state = d.file(f"candidate-api-{number}")
        assert hop["candidate_record_id"] == f"candidate-api-{number}"
        assert hop["file_state_record_id"] == state.record_id
        assert hop["execution_id"] == lease.payload["execution_id"]
        assert hop["lease_granted_position"] == lease.position
        assert hop["base_snapshot_id"] == base == state.base_snapshot_id
        assert hop["snapshot_id"] == state.snapshot_id
        if number > 1:
            opened = openings[number - 2]
            assert hop["revision_opened_position"] == opened.position
            assert hop["revision_source_record_ids"] == opened.payload["source_record_ids"]
        base = state.snapshot_id
    assert not [record for record in earlier_core_records(d) if record in json.dumps(handoff)]


def test_the_audit_judges_the_final_candidate_with_the_final_check_alone() -> None:
    d = Delivery()
    audit = d.at("final_audit")
    (check,) = d.produced("check_result", node=d.at("final_acceptance").node)
    (report,) = d.produced("verification_report", node=audit.node)
    packet = evidence(audit)
    assert packet["batch_assessment"] is None
    assert packet["candidate_record_ids"] == ["candidate-api-3"]
    assert [item["record_id"] for item in packet["mandatory_check_receipts"]] == [check.record_id]
    assert {
        "candidate-api-1",
        "candidate-api-2",
        *ids(d.checks("candidate-core-2")),
    }.isdisjoint(packet["evidence_aliases"].values())
    assert report.outcome == "passed"
    assert d.report("candidate-core-2").record_id in report.evaluated_record_ids
    assert (
        "accepted_predecessor_handoffs"
        in summarize_graph_node_prompt(audit.context)["prompt_sections"]
    )


def lineage_damage() -> list[str]:
    return [
        *[f"lease {n}" for n in range(1, REVISIONS + 1)],
        *[f"opening {n}" for n in range(1, REVISIONS)],
        "candidate",
        "file state",
        "review",
    ]


@pytest.mark.parametrize("damage", lineage_damage())
def test_a_broken_dependent_lineage_cannot_be_audited(damage: str) -> None:
    d = Delivery()
    audit = d.at("final_audit").node
    (gate,) = [node for node, kind in node_kinds_view(d.state).items() if kind == "final_gate"]
    assert not semantic_final_gate_blockers(d.state, gate)
    kind, _, number = damage.partition(" ")
    if kind in {"lease", "opening"}:
        chosen = (
            d.events("lease_granted", node_id=d.turns("api", "worker")[0].node)
            if kind == "lease"
            else d.events("task_revision_opened", unit_id=d.unit_ids["api"])
        )[int(number) - 1]
        # Identical file bytes under a different authority still prove nothing.
        damaged = d.run.replay(
            lambda event: (
                {**event.payload, "base_snapshot_id": "different-authority"}
                if event is chosen
                else event.payload
            )
        )
        assert semantic_final_gate_blockers(damaged, gate)
    else:
        lost = {
            "candidate": "candidate-api-2",
            "file state": d.file("candidate-api-2").record_id,
            "review": d.report("candidate-api-1").record_id,
        }[damage]
        damaged = d.run.replay(
            lambda event: (
                None
                if event.event_type in {"output_record_accepted", "file_state_accepted"}
                and event.payload.get("record_id") == lost
                else event.payload
            )
        )
    assert not final_audit_predecessor_handoffs(damaged, audit)
    with pytest.raises(DecisionContractResolutionError, match="handoff"):
        resolve_verification_decision_context(damaged, audit)


def test_a_dependent_built_on_the_rejected_predecessor_cannot_be_audited() -> None:
    """Its own lease, baseline and file state agree. Only the predecessor differs."""
    d = Delivery()
    first = d.turns("api", "worker")[0].context
    accepted, rejected = (d.file(f"candidate-core-{n}").snapshot_id for n in (2, 1))
    moved: set[str] = set()

    def rebase(event: EventEnvelope) -> dict[str, Any]:
        payload = event.payload
        owned = first.execution_id in (
            payload.get("execution_id"),
            str(payload.get("record_id")).removeprefix("file-state-"),
        )
        changed = {
            key: rejected
            for key in ("base_snapshot_id", "lease_base_snapshot_id")
            if owned and payload.get(key) == accepted
        }
        moved.update([event.event_type] if changed else [])
        return {**payload, **changed} if changed else payload

    damaged = d.run.replay(rebase)
    assert {"lease_granted", "runner_baseline_recorded", "file_state_accepted"} <= moved
    audit = d.at("final_audit").node
    assert not final_audit_predecessor_handoffs(damaged, audit)
    with pytest.raises(DecisionContractResolutionError, match="handoff"):
        resolve_verification_decision_context(damaged, audit)


# -- completion --


def test_repaired_batches_complete_the_run_without_corrective_work() -> None:
    d = Delivery()
    core, api = d.units["core"], d.units["api"]
    assert (core.revision, core.accepted_candidate_id) == (2, "candidate-core-2")
    assert (api.revision, api.accepted_candidate_id) == (3, "candidate-api-3")
    assert all(
        facts.unit.status == "closed" and facts.task_state == "accepted"
        for facts in task_units_view(d.state).values()
    )
    assert completion_decision_passed(d.state)
    assert not d.events("node_created", semantic_stage="corrective_work")
    assert not any(
        lease.state in {"active", "suspended"} for lease in leases_view(d.state).values()
    )
    rebuilt = build_projection(d.run.events)
    assert task_units_view(rebuilt) == task_units_view(d.state)
    assert input_bindings_view(rebuilt) == input_bindings_view(d.state)
    assert task_region_snapshot_authority_view(rebuilt) == (
        task_region_snapshot_authority_view(d.state)
    )


# -- final acceptance ----------------------------------------------------------------


def test_the_final_check_runs_on_and_cites_only_accepted_batches() -> None:
    d = Delivery()
    (check,) = d.produced("check_result", node=d.at("final_acceptance").node)
    final = d.file("candidate-api-3")
    assert check.value.status == "passed"
    assert check.value.execution_snapshot_id == check.value.base_snapshot_id == final.snapshot_id
    assert check.value.execution_snapshot_ref == final.git.ref
    accepted = ("candidate-core-2", "candidate-api-3")
    assert {d.file(name).record_id for name in accepted} <= set(check.file_state_record_ids)
    assert {d.report(name).record_id for name in accepted} <= set(
        check.verification_report_record_ids
    )
    assert "candidate-core-2" in check.candidate_record_ids
    assert earlier_core_records(d).isdisjoint(check.evaluated_record_ids)


def before_final_acceptance(*extra: dict[str, Any], commit: bool = True) -> DecisionRun:
    """The delivery just before its final check was leased, optionally altered."""
    d = Delivery()
    node, final = d.at("final_acceptance").node, d.file("candidate-api-3").record_id
    (lease,) = d.events("lease_granted", node_id=node)
    history: list[EventEnvelope] = []
    for event in d.run.events[: d.run.events.index(lease)]:
        if not commit and event.payload.get("record_id") == final:
            git = {**event.payload["git"], "commit_sha": None}
            event = event.model_copy(update={"payload": {**event.payload, "git": git}})
        history.append(event)
    for payload in extra:
        history.append(
            lease.model_copy(
                update={
                    "event_id": "explicit-authority",
                    "event_type": "node_authority_changed",
                    "position": history[-1].position + 1,
                    "payload": {"node_id": node, **payload},
                }
            )
        )
    return replace(d.run.fork(), events=history, state=build_projection(history))


def test_the_final_check_is_leased_on_the_last_accepted_batch() -> None:
    """The scheduler offers the routine's own snapshot. Accepted evidence decides."""
    d = Delivery()
    node, final = d.at("final_acceptance").node, d.file("candidate-api-3").snapshot_id
    assert final != d.file("candidate-core-2").snapshot_id
    assert before_final_acceptance().lease()[node].base_snapshot_id == final
    agreeing = before_final_acceptance(
        {"base_snapshot_selection": "explicit_snapshot", "base_snapshot_candidate_id": final}
    )
    assert agreeing.lease()[node].base_snapshot_id == final


def test_a_conflicting_explicit_authority_defers_the_final_check() -> None:
    node = Delivery().at("final_acceptance").node
    run = before_final_acceptance({"base_snapshot_selection": "run_baseline"})
    assert node not in run.lease()
    assert "final_acceptance_snapshot_selection_conflicts_with_evidence" in [
        event.payload["reason"]
        for event in run.events
        if event.event_type == "node_deferred" and event.payload["node_id"] == node
    ]


async def test_the_final_check_refuses_a_snapshot_without_a_commit(tmp_path: Path) -> None:
    node = Delivery().at("final_acceptance").node
    context = before_final_acceptance(commit=False).lease()[node]
    assert context.base_snapshot_id == Delivery().file("candidate-api-3").snapshot_id
    with pytest.raises(CheckCommandBindingError, match="accepted commit identity"):
        await _execute_check_command(
            replace(context, worktree_path=str(tmp_path)), FilesystemArtifactStore(tmp_path)
        )
