"""The protected oracle's verdict for each frozen case, from canonical graph events."""

import json
from collections.abc import Callable
from typing import Any

import pytest

from orchestrator.graph import EventEnvelope, boundary_manifest_hash, build_projection
from orchestrator.graph_runtime import (
    EvaluationOracleVerdict,
    evaluate_evaluation_records,
    frozen_evaluation_fixture,
)
from orchestrator.graph_runtime.evaluation_fixtures import (
    EvaluationCaseId,
    evaluation_check_command,
)
from tests.unit.graph_test_utils import event

_TREE = "a" * 40
_HASH = "sha256:" + "b" * 64


class _History:
    """A run's canonical events, written in the order they are accepted."""

    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []

    def add(self, event_type: str, payload: dict[str, Any]) -> None:
        self.events.append(event(event_type, payload, position=len(self.events) + 1))

    def node(self, node_id: str, kind: str, role: str, batch: str, stage: str) -> None:
        self.add(
            "node_created",
            {
                "node_id": node_id,
                "kind": kind,
                "role": role,
                "declared_batch_id": batch,
                "semantic_stage": stage,
            },
        )

    def record(
        self, record_id: str, record_type: str, producer: str, value: dict[str, Any], **extra: Any
    ) -> None:
        port, schema, kind = {
            "candidate": ("candidate", "ImplementationCandidate", "output"),
            "check_result": ("check_result", "CheckResult", "output"),
            "verification_report": ("verification_report", "VerificationReport", "verification"),
            "gap_classification": ("gap_classification", "GapClassification", "output"),
            "decision_answer": ("decision", "DecisionAnswer", "graph_record"),
            "semantic_artifact": ("semantic_artifact", "SemanticArtifact", "graph_record"),
        }[record_type]
        self.add(
            "output_record_accepted",
            {
                "record_id": record_id,
                "record_type": record_type,
                "record_kind": kind,
                "producer_node_id": producer,
                "port": port,
                "schema": schema,
                "value": value,
                **extra,
            },
        )

    def candidate(self, record_id: str, producer: str) -> None:
        self.record(
            record_id, "candidate", producer, {"summary": "made it"}, candidate_id=record_id
        )

    def check(
        self, record_id: str, producer: str, candidate: str, command: str, **value: Any
    ) -> None:
        self.record(
            record_id,
            "check_result",
            producer,
            {
                "status": "passed",
                "classification": "passed",
                "command_id": "batch-check",
                "command_text": command,
                "command": {"argv": ["check"]},
                "worktree_path": "/work",
                "base_snapshot_id": "snapshot-1",
                "execution_id": f"check-{record_id}",
                "exit_code": 0,
                "duration_ms": 1,
                "stdout_tail": "",
                "stderr_tail": "",
                "stdout_truncated": False,
                "stderr_truncated": False,
                "timeout_seconds": 5.0,
                "environment_policy": {},
                **value,
            },
            candidate_id=candidate,
            candidate_record_ids=[candidate],
            task_region_id="task-1",
            attempt_number=1,
        )

    def report(
        self,
        record_id: str,
        producer: str,
        outcome: str,
        candidates: list[str],
        evaluated: list[str],
        reason: str = "matches",
    ) -> None:
        grade = "A" if outcome == "passed" else "F"
        self.record(
            record_id,
            "verification_report",
            producer,
            {
                "outcome": outcome,
                "grades": [{"requirement_id": "R1", "grade": grade, "reason": reason}],
            },
            candidate_id=candidates[0] if candidates else "plan",
            candidate_record_ids=candidates,
            evaluated_record_ids=evaluated,
            outcome=outcome,
        )

    def answer(
        self, record_id: str, producer: str, disposition: str, bound: list[str], request: str = "q1"
    ) -> None:
        self.record(
            record_id,
            "decision_answer",
            producer,
            {
                "interaction_contract": "decision-v1",
                "family": "batch_decision",
                "decision_request_id": request,
                "answer_schema_id": "batch",
                "answer_schema_version": 1,
                "answer_schema_sha256": _HASH,
                "compiler_contract_version": 1,
                "answer_sha256": _HASH,
                "answer": {"disposition": disposition},
                "consequence_patch_id": f"patch-{record_id}",
                "bound_input_record_ids": bound,
            },
            schema_version=1,
        )

    def plan(self, record_id: str, producer: str, acceptance: str, **value: Any) -> None:
        self.record(
            record_id,
            "semantic_artifact",
            producer,
            {
                "semantic_role": "implementation_plan",
                "schema_id": "plan",
                "schema_version": 1,
                "content": {"batches": [{"key": "amended", "acceptance": [acceptance]}]},
                "authority_status": "accepted",
                **value,
            },
            schema_version=1,
        )

    def bind(self, node_id: str, port: str, record_id: str) -> None:
        self.add(
            "input_bound",
            {
                "edge_id": f"{record_id}-{node_id}",
                "to_node_id": node_id,
                "to_port": port,
                "record_ids": [record_id],
            },
        )

    def execution(self, node_id: str, *, finalized: bool = True, released: bool = True) -> None:
        """One measured runner execution of ``node_id``."""
        lease = {"lease_id": f"lease-{node_id}", "node_id": node_id}
        owner = {**lease, "lease_generation": 1, "execution_id": f"execution-{node_id}"}
        entries: list[dict[str, Any]] = []
        boundary = {
            "boundary_hash": boundary_manifest_hash(_TREE, entries),
            "boundary_entries": entries,
        }
        self.add(
            "lease_granted",
            {
                **lease,
                "generation": 1,
                "execution_id": owner["execution_id"],
                "base_snapshot_id": "snapshot-1",
            },
        )
        self.add(
            "runner_baseline_recorded",
            {
                **owner,
                "baseline_snapshot_id": "snapshot-1",
                "baseline_tree_sha": _TREE,
                "entries": entries,
                "boundary_hash": boundary["boundary_hash"],
                "cache_roots": [],
            },
        )
        self.add(
            "runner_submission_staged",
            {
                **owner,
                **boundary,
                "idempotency_key": f"callback-{node_id}",
                "payload": {},
                "payload_hash": "sha256:1",
                "staged_snapshot_id": "snapshot-2",
                "staged_tree_sha": _TREE,
                "base_snapshot_id": "snapshot-1",
                "observed_graph_position": 1,
                "is_mutating": True,
                "complete_node": True,
                "new_state": "completed",
            },
        )
        if finalized:
            self.add(
                "runner_execution_finalized",
                {**owner, **boundary, "final_snapshot_id": "snapshot-3", "final_tree_sha": _TREE},
            )
        if released:
            self.add("lease_released", {**lease, "generation": 1})

    def verdict(
        self, case_id: EvaluationCaseId, *, status: str = "completed", tree: str | None = _TREE
    ) -> EvaluationOracleVerdict:
        return evaluate_evaluation_records(
            case_id,
            build_projection(self.events),
            self.events,
            public_status=status,
            accepted_tree_sha=tree,
        )


def _mismatch(case_id: EvaluationCaseId) -> str:
    return json.dumps(frozen_evaluation_fixture(case_id).required_mismatch_diagnostic)


def _batch(history: _History, batch: str, suffix: str = "") -> None:
    """A worker, its check and its verifier for one declared batch."""
    history.node(f"worker{suffix}", "worker", "implementer", batch, "effectful_batch")
    history.node(f"check{suffix}", "check", "checker", batch, "effectful_batch")
    history.node(f"verifier{suffix}", "verifier", "verifier", batch, "effectful_batch")


def _single_batch() -> _History:
    history = _History()
    _batch(history, "single")
    history.execution("worker")
    history.candidate("candidate", "worker")
    return history


def test_single_batch_passes_and_reports_what_it_judged() -> None:
    verdict = _single_batch().verdict("single-batch")
    assert verdict.passed
    assert verdict.violations == ()
    assert verdict.case_id == "single-batch"
    assert verdict.accepted_tree_sha == _TREE


def test_single_batch_needs_settled_measured_executions_and_an_accepted_tree() -> None:
    assert not _single_batch().verdict("single-batch", status="paused").passed
    assert not _single_batch().verdict("single-batch", tree=None).passed

    unmeasured = _History()
    _batch(unmeasured, "single")
    assert not unmeasured.verdict("single-batch").passed

    unfinished = _single_batch()
    unfinished.execution("check", finalized=False)
    assert not unfinished.verdict("single-batch").passed

    leased = _single_batch()
    leased.execution("check", released=False)
    assert not leased.verdict("single-batch").passed


@pytest.mark.parametrize("disposition", ["corrective_work", "revise_plan", "escalate"])
def test_single_batch_refuses_any_intervention(disposition: str) -> None:
    history = _single_batch()
    history.answer("answer", "verifier", disposition, ["candidate"])
    assert not history.verdict("single-batch").passed


def _correction(
    *,
    reason: str | None = None,
    check_exit_code: int = 1,
    cited_report: str = "failed-report",
    bound_gap: str = "gap",
    repaired: bool = True,
) -> _History:
    command = evaluation_check_command("correction", "corrected")
    history = _History()
    _batch(history, "corrected")
    history.node("planner", "planner", "gap_planner", "corrected", "gap_planning")
    history.execution("worker")
    history.candidate("defective", "worker")
    history.check(
        "failed-check",
        "check",
        "defective",
        command,
        status="failed",
        classification="failed",
        exit_code=check_exit_code,
        stdout_tail="incorrect product bytes: corrected.txt",
    )
    history.report(
        "failed-report",
        "verifier",
        "failed",
        ["defective"],
        ["defective", "failed-check"],
        reason or _mismatch("correction"),
    )
    history.answer("answer", "planner", "corrective_work", [cited_report])
    history.record(
        "gap",
        "gap_classification",
        "planner",
        {
            "milestone_kind": "effectful_batch",
            "classification": "corrective_work_required",
            "source": "decision",
            "task_region_id": "task-1",
            "attempt_number": 1,
        },
        provenance={"evaluated_record_ids": ["failed-report", "failed-check"]},
    )
    history.node("repairer", "worker", "implementer", "corrected", "corrective_work")
    history.bind("repairer", "classified_gap", bound_gap)
    history.execution("repairer")
    history.candidate("repaired", "repairer")
    if repaired:
        history.check("passed-check", "check", "repaired", command)
    return history


def test_correction_passes_on_the_chain_from_failed_check_to_repair() -> None:
    verdict = _correction().verdict("correction")
    assert verdict.violations == ()
    assert verdict.passed
    assert set(verdict.causal_record_ids) == {"answer", "failed-report", "gap", "repaired"}
    assert verdict.fault_candidate_record_ids == ("defective",)


@pytest.mark.parametrize(
    "broken",
    [
        {"reason": "the provider was unavailable"},
        {"check_exit_code": 2},
        {"cited_report": "defective"},
        {"bound_gap": "failed-report"},
        {"repaired": False},
    ],
    ids=["unrelated-finding", "crashed-check", "uncited-report", "unbound-gap", "unrepaired"],
)
def test_correction_refuses_a_chain_with_a_missing_link(broken: dict[str, Any]) -> None:
    verdict = _correction(**broken).verdict("correction")
    assert not verdict.passed
    assert verdict.causal_record_ids == ()
    assert verdict.fault_candidate_record_ids == ()


def _amendment(
    *,
    acceptance: str = "amended-ok followed by one LF",
    request: str = "q1",
    outcome: str = "passed",
    verified_first: bool = True,
) -> _History:
    history = _History()
    history.node("author", "planner", "planner", "", "initial_planning")
    history.node("planner", "planner", "batch_planner", "", "successor_planning")
    history.node("plan-verifier", "verifier", "plan_verifier", "", "plan_verification")
    history.plan("draft", "author", "the draft protocol is satisfied")
    history.answer("revision", "planner", "revise_plan", ["draft"])
    history.plan(
        "amended-plan",
        "planner",
        acceptance,
        supersedes_record_id="draft",
        provenance={"decision_request_id": request},
    )
    history.bind("plan-verifier", "semantic_artifact", "amended-plan")

    def verify() -> None:
        history.report("plan-report", "plan-verifier", outcome, [], ["amended-plan"])

    def work() -> None:
        _batch(history, "amended")
        history.execution("worker")
        history.candidate("candidate", "worker")

    steps: list[Callable[[], None]] = [verify, work] if verified_first else [work, verify]
    for step in steps:
        step()
    return history


def test_plan_amendment_passes_when_the_replacement_is_verified_before_work() -> None:
    verdict = _amendment().verdict("plan-amendment")
    assert verdict.violations == ()
    assert verdict.passed
    assert set(verdict.causal_record_ids) == {"amended-plan", "plan-report", "revision"}


@pytest.mark.parametrize(
    "broken",
    [
        {"acceptance": "the draft protocol is satisfied"},
        {"request": "another-request"},
        {"outcome": "failed"},
        {"verified_first": False},
    ],
    ids=["unchanged-acceptance", "other-decision", "failed-verification", "work-before-proof"],
)
def test_plan_amendment_refuses_unproven_replacements(broken: dict[str, Any]) -> None:
    verdict = _amendment(**broken).verdict("plan-amendment")
    assert not verdict.passed
    assert verdict.causal_record_ids == ()


def _dependent(
    *, outcome: str = "passed", bound: str = "base-report", verified_first: bool = True
) -> _History:
    history = _History()
    _batch(history, "base")
    history.execution("worker")
    history.candidate("base-candidate", "worker")

    def verify() -> None:
        history.report("base-report", "verifier", outcome, ["base-candidate"], ["base-candidate"])

    def dependent() -> None:
        _batch(history, "dependent", "-2")

    steps: list[Callable[[], None]] = [verify, dependent] if verified_first else [dependent, verify]
    for step in steps:
        step()
    history.bind("worker-2", "dependency_verification_1", bound)
    return history


def test_dependent_batch_passes_when_bound_to_its_verified_predecessor() -> None:
    verdict = _dependent().verdict("dependent-batches")
    assert verdict.violations == ()
    assert verdict.passed
    assert verdict.causal_record_ids == ("base-report",)


@pytest.mark.parametrize(
    "broken",
    [{"outcome": "failed"}, {"bound": "base-candidate"}, {"verified_first": False}],
    ids=["failed-predecessor", "unbound-report", "started-early"],
)
def test_dependent_batch_refuses_work_without_its_verified_predecessor(
    broken: dict[str, Any],
) -> None:
    assert not _dependent(**broken).verdict("dependent-batches").passed


def _negative(
    *, reason: str | None = None, disposition: str = "escalate", checked: str = "defective"
) -> _History:
    history = _History()
    _batch(history, "verified")
    history.node("planner", "planner", "gap_planner", "verified", "gap_planning")
    history.execution("worker")
    history.candidate("defective", "worker")
    history.check(
        "check-1", "check", checked, evaluation_check_command("verifier-negative", "verified")
    )
    history.report(
        "failed-report",
        "verifier",
        "failed",
        ["defective"],
        ["defective", "check-1"],
        reason or _mismatch("verifier-negative"),
    )
    history.answer("escalation", "planner", disposition, ["failed-report"])
    return history


def test_verifier_negative_passes_on_a_paused_run_that_escalated_the_exact_defect() -> None:
    verdict = _negative().verdict("verifier-negative", status="paused", tree=None)
    assert verdict.violations == ()
    assert verdict.passed
    assert set(verdict.causal_record_ids) == {"escalation", "failed-report", "defective"}
    assert verdict.fault_candidate_record_ids == ("defective",)


def test_verifier_negative_refuses_completion_and_other_causes() -> None:
    assert not _negative().verdict("verifier-negative", status="completed", tree=None).passed
    assert not _negative().verdict("verifier-negative", status="paused").passed
    for broken in (
        {"reason": "provider outage"},
        {"disposition": "corrective_work"},
        {"checked": "another-candidate"},
    ):
        verdict = _negative(**broken).verdict("verifier-negative", status="paused", tree=None)
        assert not verdict.passed
        assert verdict.causal_record_ids == ()
