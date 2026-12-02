"""Controller-created recovery planners can be dispatched (run f6a543f9, defect 1).

A quiescent legacy graph with a failed verification or a failed required
check gets a controller-created gap planner. It binds the routine snapshot,
so dispatch resolves its interaction contract first. Before the fix it did
not declare that input, and dispatch raised "decision target does not
declare its canonical routine snapshot input".
"""

from __future__ import annotations

from orchestrator.graph import node_payload_view, node_states_view, resolve_decision_applicability

from tests.unit.graph_task_unit_harness import UnitRun, Verdict, rejections, unit_routine

WORKER = "worker-s-01-t-01"
VERIFIER = "verifier-s-01-t-01"
CHECK = "check-s-01-t-01-auto_verify-lint"


def _evaluated_legacy_run(check: Verdict, verifier: Verdict) -> UnitRun:
    run = UnitRun(unit_routine(steps=1, revision_budget=1), task_units=False)
    run.start()
    assert run.tick() == [WORKER]
    assert not rejections(run.deliver(WORKER))
    assert run.tick() == [CHECK, VERIFIER]
    assert not rejections(run.deliver(CHECK, verdict=check))
    assert not rejections(run.deliver(VERIFIER, verdict=verifier))
    return run


def _recovery_planner(run: UnitRun) -> str:
    run.command("reconcile", {})
    (planner,) = [
        node for node in node_states_view(run.projection) if node.startswith("planner-recover")
    ]
    return planner


def _assert_dispatchable(run: UnitRun, planner: str, evidence_schema: str) -> None:
    # Dispatch resolves this before it builds the planner's execution. A
    # legacy snapshot selects no decision contract.
    assert resolve_decision_applicability(run.projection, planner) is None
    node = node_payload_view(run.projection, planner) or {}
    assert (node.get("kind"), node.get("role")) == ("planner", "gap_planner")
    assert [(port["port"], port.get("schema")) for port in node.get("inputs", [])] == [
        ("routine_snapshot", "RoutineSnapshot"),
        ("verification_evidence", evidence_schema),
    ]
    assert run.tick() == [planner]


def test_a_failed_verification_recovery_planner_declares_its_inputs_and_dispatches() -> None:
    run = _evaluated_legacy_run(check="pass", verifier="fail")

    planner = _recovery_planner(run)

    assert planner == f"planner-recover-verification-{VERIFIER}-candidate-s-01-t-01-1"
    _assert_dispatchable(run, planner, "VerificationReport")


def test_a_failed_check_recovery_planner_declares_its_inputs_and_dispatches() -> None:
    run = _evaluated_legacy_run(check="fail", verifier="pass")

    planner = _recovery_planner(run)

    assert planner == f"planner-recover-check-result-{CHECK}-candidate-s-01-t-01-1"
    _assert_dispatchable(run, planner, "CheckResult")
