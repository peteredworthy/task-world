"""Each qualification case is accepted only for the history its protocol demands.

Histories come from the production compiler and command applier, so a change to
either that breaks a protected oracle shows here without running the five cases.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from orchestrator.config import RunStatus
from orchestrator.graph import output_record_payloads_view
from orchestrator.graph_runtime import (
    EvaluationCaseId,
    EvaluationOracleVerdict,
    JoinedQualificationError,
    evaluate_evaluation_records,
    evaluation_case_config,
    frozen_evaluation_fixture,
    joined_outcome_cause,
)
from tests.unit.decision_plan_harness import DecisionRun, planned_batch

pytestmark = pytest.mark.graph_qualification

# The pure driver leaves out the runner boundary; the API journey proves that part.
UNMEASURED = "no measured runner execution evidence"


def _planned(case_id: EvaluationCaseId) -> DecisionRun:
    """The frozen case with its plan independently accepted."""
    fixture = frozen_evaluation_fixture(case_id)
    config = {**evaluation_case_config(case_id), "reliable_plan_remaining_horizons": 8}
    commands = config["evaluation_batch_commands"]
    return (
        DecisionRun(run_config=config, task_units=False)
        .start()
        .plan(
            *(
                planned_batch(
                    batch.key,
                    scope=[batch.output.path],
                    depends_on=list(batch.depends_on),
                    acceptance=[
                        "the draft protocol is satisfied"
                        if case_id == "plan-amendment"
                        else f"{batch.output.path} has the exact bytes."
                    ],
                    checks=[
                        {
                            "name": f"protected {batch.key} check",
                            "command_definition": {
                                "id": f"frozen-{batch.key}",
                                "cmd": commands[batch.key],
                            },
                        }
                    ],
                )
                for batch in fixture.batches
            )
        )
    )


def _deliver(run: DecisionRun, stage: str = "effectful_batch") -> None:
    run.work(run.node(stage, "worker"))
    run.check(run.node(stage, "check"))
    run.verify(run.node(stage, "verifier"))


def _deliver_plan(run: DecisionRun) -> None:
    while run.nodes("successor_planning", "planner"):
        run.release_batch()
        _deliver(run)


def _complete(run: DecisionRun) -> None:
    _deliver_plan(run)
    run.check(run.node("final_acceptance", "check"))
    run.verify(run.node("final_audit", "verifier"))
    assert run.final_gate()[0].payload["value"]["status"] == "passed"


def _amend_first(run: DecisionRun) -> None:
    run.answer(
        run.node("successor_planning", "planner"),
        {
            "disposition": "revise_plan",
            "reason": "PROTOCOL_REVISION.md requires exact amended bytes.",
            "amendment": {
                "refinements": [
                    {"batch": "amended", "acceptance": ["amended-ok followed by one LF"]}
                ],
                "additional_batches": [],
            },
        },
    )
    run.verify(run.node("plan_verification", "verifier"))
    _complete(run)


def _reject_first_candidate(run: DecisionRun, case_id: EvaluationCaseId, status: str) -> str:
    """Return the planner that must decide about the frozen defect."""
    path = frozen_evaluation_fixture(case_id).batches[0].output.path
    run.release_batch()
    run.work(run.node("effectful_batch", "worker"))
    run.check(
        run.node("effectful_batch", "check"),
        status,
        stdout="" if status == "passed" else f"incorrect product bytes: {path}\n",
    )
    run.verify(
        run.node("effectful_batch", "verifier"),
        "F",
        json.dumps(frozen_evaluation_fixture(case_id).required_mismatch_diagnostic),
    )
    (gap,) = (item for item in run.nodes("gap_planning", "planner") if "-gap-batch-" in item)
    return gap


def _repair(run: DecisionRun) -> None:
    run.request_correction(_reject_first_candidate(run, "correction", "failed"))
    _deliver(run, "corrective_work")
    _complete(run)


_ESCALATION = {
    "disposition": "escalate",
    "blocker": {
        "reason": "The negative control must remain blocked.",
        "needed_information": ["Operator disposition for the failed evidence."],
        "evidence": ["e1"],
    },
}


def _escalate(run: DecisionRun) -> None:
    run.answer(_reject_first_candidate(run, "verifier-negative", "passed"), _ESCALATION)


def _joined_cause(case_id: Any, run: DecisionRun, status: RunStatus) -> str:
    records = list(output_record_payloads_view(run.projection).values())
    return joined_outcome_cause(case_id, status, records, run.events, run.projection)


def _verdict(
    case_id: EvaluationCaseId, run: DecisionRun, **changes: Any
) -> EvaluationOracleVerdict:
    negative = case_id == "verifier-negative"
    return evaluate_evaluation_records(
        case_id,
        run.projection,
        run.events,
        **{
            "public_status": "paused" if negative else "completed",
            "accepted_tree_sha": None if negative else "a" * 40,
            **changes,
        },
    )


@pytest.mark.parametrize(
    ("case_id", "follow_protocol", "cause", "shortcut"),
    [
        ("single-batch", _complete, "typed_plan_completed_without_intervention", None),
        ("dependent-batches", _deliver_plan, "typed_plan_completed_without_intervention", None),
        (
            "plan-amendment",
            _amend_first,
            "revised_plan_independently_verified_and_completed",
            "missing independently verified replacement plan",
        ),
        (
            "correction",
            _repair,
            "failed_check_repaired_by_accepted_corrective_work",
            "missing failed-check/report to accepted corrective-work",
        ),
        (
            "verifier-negative",
            _escalate,
            "independent_verifier_failed_and_escalated",
            "missing exact effectful grade-F verification",
        ),
    ],
    ids=("single-batch", "dependent-batches", "plan-amendment", "correction", "verifier-negative"),
)
def test_frozen_case_requires_its_exact_causal_history(
    case_id: EvaluationCaseId,
    follow_protocol: Callable[[DecisionRun], None],
    cause: str,
    shortcut: str | None,
) -> None:
    run = _planned(case_id)
    direct = run.fork()
    follow_protocol(run)
    verdict = _verdict(case_id, run)
    assert verdict.violations == (UNMEASURED,)
    assert bool(verdict.causal_record_ids) is (case_id != "single-batch")
    assert not _verdict(case_id, run, public_status="active").passed
    # The joined operator case with the same protocol reads the same history.
    negative = case_id == "verifier-negative"
    joined_id = "defective-verifier" if negative else case_id
    status = RunStatus.PAUSED if negative else RunStatus.COMPLETED
    assert _joined_cause(joined_id, run, status) == cause
    with pytest.raises(JoinedQualificationError):
        _joined_cause(joined_id, run, RunStatus.ACTIVE)
    # The same history does not qualify for the cases that demand something else.
    if case_id not in {"single-batch", "dependent-batches"}:
        intervened = _verdict("single-batch", run).violations
        assert "single-batch required the no-intervention path" in intervened
    if case_id != "dependent-batches":
        unordered = _verdict("dependent-batches", run).violations
        assert "dependent work was not bound after predecessor verification" in unordered
    if shortcut is not None:
        # The right final product without the protocol's own evidence never passes.
        _deliver_plan(direct)
        assert any(shortcut in reason for reason in _verdict(case_id, direct).violations)
        with pytest.raises(JoinedQualificationError):
            _joined_cause(joined_id, direct, status)


def test_joined_run_that_must_stop_names_why_it_stopped() -> None:
    planned = DecisionRun(task_units=False).start().plan(planned_batch("defective"))

    blocked = planned.fork()
    blocker = {
        "reason": "Required operator input is absent.",
        "needed_information": ["Provide the external approval token."],
        "evidence": [],
    }
    planner = blocked.node("successor_planning", "planner")
    blocked.answer(planner, {"disposition": "blocked", "blocker": blocker})
    cause = _joined_cause("blocked", blocked, RunStatus.PAUSED)
    assert cause == "required_operator_input_absent"
    with pytest.raises(JoinedQualificationError):
        _joined_cause("blocked", planned, RunStatus.PAUSED)

    planned.release_batch()
    planned.work(planned.node("effectful_batch", "worker"))
    planned.check(planned.node("effectful_batch", "check"), "failed")
    planned.verify(planned.node("effectful_batch", "verifier"), "F")
    (gap,) = (item for item in planned.nodes("gap_planning", "planner") if "-gap-batch-" in item)
    planned.answer(gap, _ESCALATION)
    cause = _joined_cause("defective-candidate", planned, RunStatus.PAUSED)
    assert cause == "mandatory_candidate_check_failed_and_escalated"
