"""Controller-created recovery planners can be dispatched (run f6a543f9, defect 1).

A quiescent legacy graph with a failed verification or a failed required
check gets a controller-created gap planner. It binds the routine snapshot,
so dispatch resolves its interaction contract first. Before the fix it did
not declare that input, and dispatch raised "decision target does not
declare its canonical routine snapshot input".
"""

from __future__ import annotations

from typing import Any

from orchestrator.graph import (
    FakeClock,
    GraphCommandContext,
    GraphProjection,
    SequentialIdGenerator,
    apply_command,
    build_projection,
    node_kinds_view,
    node_payload_view,
    node_states_view,
    reduce_event,
    resolve_correction_decision_context,
    resolve_decision_applicability,
)
from orchestrator.graph_runtime import GraphDispatchContext, render_graph_node_prompt

from tests.unit.graph_task_unit_harness import (
    UnitRun,
    Verdict,
    durable_event,
    rejections,
    unit_routine,
)
from tests.unit.test_gap_correction_decision import correction_world_events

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


def test_a_reliable_plan_recovery_planner_is_answered_as_a_correction_decision() -> None:
    """A decision-v1 run's controller-created gap planner reaches its runner.

    Without the `gap_planning` stage and its decision outputs, dispatch failed
    with "decision-v1 snapshot is bound to an unrecognized role/stage".
    """
    events = correction_world_events(with_gap_planner=False)
    projection = build_projection(events)
    clock, ids = FakeClock(), SequentialIdGenerator()

    def command(projection: GraphProjection, name: str) -> GraphProjection:
        context = GraphCommandContext(
            run_id=events[0].run_id, current_graph_position=events[-1].position
        )
        for emitted in apply_command(projection, events, name, {}, context, clock, ids):
            positioned = durable_event(emitted, events[-1].position + 1)
            projection = reduce_event(projection, positioned)
            events.append(positioned)
        return projection

    for name in ("accept_run", "start", "reconcile"):
        projection = command(projection, name)

    (planner,) = [
        node for node in node_states_view(projection) if node.startswith("planner-recover")
    ]
    node: dict[str, Any] = node_payload_view(projection, planner) or {}
    assert (node["role"], node["semantic_stage"]) == ("gap_planner", "gap_planning")
    applicability = resolve_decision_applicability(projection, planner)
    assert applicability is not None
    assert (applicability.family, applicability.output_port) == ("correction_decision", "decision")
    correction = resolve_correction_decision_context(projection, planner)
    assert correction.failed_verification_record_id == "gap-evidence-report"
    prompt = render_graph_node_prompt(
        GraphDispatchContext(
            run_id=events[0].run_id,
            node_id=planner,
            node_kind=node_kinds_view(projection)[planner],
            node_role="gap_planner",
            node_payload=node,
            requirements=[],
            worktree_path="/tmp/worktree",
            lease_id="lease-1",
            lease_generation=1,
            execution_id="exec-1",
            base_snapshot_id="decision-base",
            dispatch_event_id="dispatch-1",
            graph_projection=projection,
            graph_events=list(events),
        )
    )
    assert prompt.startswith("Decision packet:")
