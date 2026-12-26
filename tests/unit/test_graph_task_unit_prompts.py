"""Revision prompts for reopened task units (slice 2).

A reopened worker is told what was judged and that its previous work is still
in the worktree. A reopened verifier re-tests the previous findings against the
task specification instead of treating them as new requirements (decision D7).
"""

from __future__ import annotations

from dataclasses import replace
import json
from typing import Any

import pytest

from orchestrator.graph import node_kinds_view, node_payload_view, node_roles_view
from orchestrator.graph_runtime import (
    GraphDispatchContext,
    render_graph_node_prompt,
    summarize_graph_node_prompt,
)
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from orchestrator.graph_runtime.prompts import (
    MAX_REVISION_PACKET_CHARS,
    _bounded_revision_findings,
    output_records_for_submit,
)

from tests.unit.graph_task_unit_harness import (
    ESCALATION_GUIDANCE,
    UnitInvariantOracle,
    UnitRun,
    Verdict,
    member_delivery_payload,
    rejections,
    unit_routine,
)

S1_WORKER = "worker-s-01-t-01"
S1_VERIFIER = "verifier-s-01-t-01"
S1_CHECK = "check-s-01-t-01-auto_verify-lint"
VERIFIER_REASON = "the change does not do what the task asks"


def _run() -> UnitRun:
    run = UnitRun(unit_routine())
    run.after_command.append(UnitInvariantOracle())
    return run.start()


def _context(run: UnitRun, node_id: str) -> GraphDispatchContext:
    lease = run.leases[node_id]
    return GraphDispatchContext(
        run_id=run.run_id,
        node_id=node_id,
        node_kind=node_kinds_view(run.projection)[node_id],
        node_role=node_roles_view(run.projection).get(node_id, ""),
        node_payload=node_payload_view(run.projection, node_id) or {},
        requirements=[],
        worktree_path="/tmp/unit-run",
        lease_id=str(lease["lease_id"]),
        lease_generation=int(lease["generation"]),
        execution_id=str(lease["execution_id"]),
        base_snapshot_id=str(lease["base_snapshot_id"]),
        dispatch_event_id=f"dispatch-{node_id}",
        graph_projection=run.projection,
        graph_events=list(run.events),
    )


def _deliver(run: UnitRun, node_id: str, verdict: Verdict = "pass") -> None:
    result = run.deliver(node_id, verdict=verdict)
    assert not rejections(result), [event.payload for event in rejections(result)]


def _reopen(run: UnitRun, *, check: Verdict = "fail", verifier: Verdict = "fail") -> None:
    assert run.tick() == [S1_WORKER]
    _deliver(run, S1_WORKER)
    assert run.tick() == [S1_CHECK, S1_VERIFIER]
    _deliver(run, S1_CHECK, check)
    _deliver(run, S1_VERIFIER, verifier)
    assert run.unit_for(S1_WORKER).unit.revision == 2


def _work_contract(prompt: str) -> dict[str, Any]:
    line = next(line for line in prompt.splitlines() if line.startswith("work_contract: "))
    return json.loads(line.removeprefix("work_contract: "))


def _verifier_packet(prompt: str) -> dict[str, Any]:
    lines = prompt.splitlines()
    return json.loads(lines[lines.index("Verifier context packet:") + 1])


def test_reopened_worker_prompt_carries_every_finding_and_continues_from_its_work() -> None:
    run = _run()
    _reopen(run)
    assert run.tick() == [S1_WORKER]

    prompt = render_graph_node_prompt(_context(run, S1_WORKER))

    assert "revision: attempt 2 of 3." in prompt
    contract = _work_contract(prompt)
    revision = contract["revision"]
    assert (revision["number"], revision["of"], revision["previous_candidate_id"]) == (
        2,
        3,
        "candidate-s-01-t-01-1",
    )
    assert any("do not revert it" in line for line in revision["instructions"])
    assert any("the verifier re-checks every finding" in line for line in revision["instructions"])
    by_source = {finding["source"]: finding for finding in revision["findings"]}
    assert by_source["verifier"]["failing_grades"] == [
        {"requirement_id": "REQ-1", "grade": "C", "reason": VERIFIER_REASON}
    ]
    assert (by_source["check"]["status"], by_source["check"]["stderr_tail"]) == (
        "failed",
        "lint failed",
    )
    assert "prior_attempt_failure" not in contract


def test_reopened_worker_delivers_the_revision_candidate() -> None:
    run = _run()
    _reopen(run)
    assert run.tick() == [S1_WORKER]

    records = output_records_for_submit(_context(run, S1_WORKER), [])

    candidate = next(record for record in records if record["port"] == "candidate")
    assert (candidate["record_id"], candidate["candidate_id"], candidate["attempt_number"]) == (
        "candidate-s-01-t-01-2",
        "candidate-s-01-t-01-2",
        2,
    )


@pytest.mark.graph_qualification
def test_builder_and_verifier_share_behavioral_test_expectations_on_retry() -> None:
    run = _run()
    for attempt in range(2):
        assert run.tick() == [S1_WORKER]
        builder = render_graph_node_prompt(_context(run, S1_WORKER))
        _deliver(run, S1_WORKER)
        assert run.tick() == [S1_CHECK, S1_VERIFIER]
        verifier = render_graph_node_prompt(_context(run, S1_VERIFIER))
        for prompt in (builder, verifier):
            assert "invariants" in prompt
            assert "input/output pairs" in prompt
            assert "below, at and above" in prompt
            assert "defined failure" in prompt
            assert "MagicMock" in prompt
        assert "independently" in builder
        assert "observed" in verifier
        if attempt == 0:
            _deliver(run, S1_CHECK)
            _deliver(run, S1_VERIFIER, "fail")


def test_first_attempt_prompts_carry_no_revision() -> None:
    run = _run()
    assert run.tick() == [S1_WORKER]
    worker_prompt = render_graph_node_prompt(_context(run, S1_WORKER))
    _deliver(run, S1_WORKER)
    assert run.tick() == [S1_CHECK, S1_VERIFIER]
    verifier_prompt = render_graph_node_prompt(_context(run, S1_VERIFIER))

    assert "revision:" not in worker_prompt
    assert "revision" not in _work_contract(worker_prompt)
    assert "previous_findings" not in _verifier_packet(verifier_prompt)
    assert "claims from the last review" not in verifier_prompt


def test_reopened_verifier_retests_previous_findings_against_the_specification() -> None:
    run = _run()
    _reopen(run)
    assert run.tick() == [S1_WORKER]
    _deliver(run, S1_WORKER)
    assert run.tick() == [S1_CHECK, S1_VERIFIER]

    prompt = render_graph_node_prompt(_context(run, S1_VERIFIER))

    assert "Candidate: candidate-s-01-t-01-2" in prompt
    assert "Revision 2 of 3: the previous candidate candidate-s-01-t-01-1 failed review." in prompt
    for rule in (
        "claims from the last review to re-test, not requirements",
        "The previous verdict is not.",
        "If it does not, drop it",
        "resolved, still open, or regressed",
        "Grade the full rubric again",
    ):
        assert rule in prompt
    packet = _verifier_packet(prompt)
    assert packet["revision"] == {
        "number": 2,
        "of": 3,
        "previous_candidate_id": "candidate-s-01-t-01-1",
    }
    # Checks re-run themselves; the verifier re-tests only its own findings.
    assert [finding["source"] for finding in packet["previous_findings"]] == ["verifier"]
    assert packet["previous_findings"][0]["failing_grades"][0]["reason"] == VERIFIER_REASON


@pytest.mark.graph_qualification
@pytest.mark.parametrize("size", [50, 16_000])
def test_revision_receipt_never_claims_undelivered_report_feedback(size: int) -> None:
    run = _run()
    _reopen(run)
    assert run.tick() == [S1_WORKER]
    _deliver(run, S1_WORKER)
    assert run.tick() == [S1_CHECK, S1_VERIFIER]
    context = replace(_context(run, S1_VERIFIER), requirements=["r" * size])
    if size == 16_000:
        with pytest.raises(InvalidExecutionContractError, match="required verifier revision"):
            summarize_graph_node_prompt(context)
        return
    receipt = summarize_graph_node_prompt(context)
    assert receipt["revision_feedback"]["omitted_findings"] == 0
    assert VERIFIER_REASON in render_graph_node_prompt(context)


def test_failure_feedback_from_an_earlier_revision_is_not_shown_again() -> None:
    run = _run()
    assert run.tick() == [S1_WORKER]
    rejected_payload = member_delivery_payload(
        run.projection,
        S1_WORKER,
        run.leases[S1_WORKER],
        verdict="pass",
        sequence=99,
        observed_graph_position=len(run.events) - 1,
    )
    rejected_payload["idempotency_key"] = "malformed-callback"
    rejected_payload["payload"]["payload_hash"] = "malformed-callback"
    del rejected_payload["payload"]["output_records"][0]["value"]
    rejected = run.command("submit_callback", rejected_payload)
    assert [event.event_type for event in rejected.events] == ["callback_rejected_conflict"]
    revision_one = _work_contract(render_graph_node_prompt(_context(run, S1_WORKER)))
    assert revision_one["prior_attempt_failure"]["event_type"] == "callback_rejected_conflict"

    _deliver(run, S1_WORKER)
    assert run.tick() == [S1_CHECK, S1_VERIFIER]
    _deliver(run, S1_CHECK, "pass")
    _deliver(run, S1_VERIFIER, "fail")
    assert run.tick() == [S1_WORKER]
    revision_two = _work_contract(render_graph_node_prompt(_context(run, S1_WORKER)))

    assert revision_two["revision"]["number"] == 2
    assert "prior_attempt_failure" not in revision_two


def test_revision_findings_keep_grades_in_order_within_the_budget() -> None:
    long_reason = "x" * 1_000
    verifier_finding = {
        "source": "verifier",
        "record_id": "verification-1",
        "failing_grades": [
            {"requirement_id": f"REQ-{index}", "grade": "C", "reason": long_reason}
            for index in range(40)
        ],
    }
    check_finding = {"source": "check", "record_id": "check-1", "stderr_tail": "lint failed"}

    kept, omitted = _bounded_revision_findings([verifier_finding, check_finding])

    assert len(json.dumps(kept, sort_keys=True)) <= MAX_REVISION_PACKET_CHARS
    first = kept[0]
    assert (
        first["failing_grades"]
        == verifier_finding["failing_grades"][: len(first["failing_grades"])]
    )
    assert first["omitted_grades"] == 40 - len(first["failing_grades"]) > 0
    # Trimming the long report leaves room for the short check finding after it.
    assert (kept[1], omitted) == (check_finding, 0)


def test_a_worker_reopened_after_an_incomplete_exit_is_told_to_finish_its_work() -> None:
    run = _run()
    assert run.tick() == [S1_WORKER]
    payload = member_delivery_payload(
        run.projection,
        S1_WORKER,
        run.leases.pop(S1_WORKER),
        verdict="pass",
        sequence=1,
        observed_graph_position=len(run.events) - 1,
        incomplete_message="Implemented the parser; tests still to write.",
    )
    file_state = next(
        record
        for record in payload["payload"]["output_records"]
        if record["record_kind"] == "file_state"
    )
    file_state["paths"] = [
        {"path": f"src/parser_{index}.py", "classification": "source"} for index in range(3)
    ]
    assert not rejections(run.command("submit_callback", payload))
    assert run.tick() == [S1_WORKER]

    contract = _work_contract(render_graph_node_prompt(_context(run, S1_WORKER)))

    revision = contract["revision"]
    assert revision["reason"] == "incomplete_submission"
    assert any("ended without submitting" in line for line in revision["instructions"])
    assert revision["findings"] == [
        {
            "source": "incomplete_submission",
            "record_id": "candidate-s-01-t-01-1",
            "final_message": "Implemented the parser; tests still to write.",
            "changed_path_count": 3,
            "changed_paths": ["src/parser_0.py", "src/parser_1.py", "src/parser_2.py"],
        }
    ]

    _deliver(run, S1_WORKER)
    assert run.tick() == [S1_CHECK, S1_VERIFIER]
    verifier_prompt = render_graph_node_prompt(_context(run, S1_VERIFIER))
    assert "previous_findings" not in _verifier_packet(verifier_prompt)
    assert "failed review" not in verifier_prompt


S1_ESCALATION = "escalate-worker-s-01-t-01"


def _escalate(run: UnitRun) -> None:
    assert run.tick() == [S1_WORKER]
    _deliver(run, S1_WORKER)
    assert run.tick() == [S1_CHECK, S1_VERIFIER]
    _deliver(run, S1_CHECK, "fail")
    _deliver(run, S1_VERIFIER, "fail")
    assert run.tick() == [S1_ESCALATION]


def test_the_escalation_planner_is_briefed_on_the_attempts_and_their_findings() -> None:
    run = UnitRun(unit_routine(revision_budget=1))
    run.after_command.append(UnitInvariantOracle())
    run.start()
    _escalate(run)

    prompt = render_graph_node_prompt(_context(run, S1_ESCALATION))

    assert "Attempts used: 1 of 1." in prompt
    assert "A finding that does not trace to the task is not a reason" in prompt
    assert "Submit exactly one recovery_plan: action retry or pause" in prompt
    packet = json.loads(prompt.splitlines()[prompt.splitlines().index("Escalation packet:") + 1])
    assert f"REQ-1 C: {VERIFIER_REASON}" in packet["latest_findings"]
    assert any(finding.startswith("check ") for finding in packet["latest_findings"])


def test_escalation_guidance_reaches_the_reopened_worker() -> None:
    run = UnitRun(unit_routine(revision_budget=1))
    run.after_command.append(UnitInvariantOracle())
    run.start()
    _escalate(run)
    _deliver(run, S1_ESCALATION, "pass")
    assert run.tick() == [S1_WORKER]

    revision = _work_contract(render_graph_node_prompt(_context(run, S1_WORKER)))["revision"]

    assert revision["reason"] == "escalation_directive"
    assert revision["guidance"] == [ESCALATION_GUIDANCE]
    assert revision["of"] == 3
