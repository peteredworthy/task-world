"""Task units revise in place: a failed evaluation reopens the same worker.

Design: docs/plans/2026-11-29-task-revision-loop.md. Every scenario runs with
the I1-I7 invariant oracle checked after every command.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from functools import cache, partial
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from orchestrator.config import StepConfig
from orchestrator.graph import (
    Actor,
    ActorKind,
    PatchCommandContext,
    TASK_REVISION_EXHAUSTED,
    TASK_UNIT_UNDECIDED,
    FakeClock,
    SequentialIdGenerator,
    TaskUnitFacts,
    compile_routine,
    apply_command,
    input_bindings_view,
    node_attempts_view,
    project_node_max_attempts,
    node_kinds_view,
    node_payload_view,
    project_final_invariant_blockers,
    project_graph_outcome,
    project_graph_projection_snapshot,
    reduce_event,
    task_region_snapshot_authority_view,
    validate_graph_routine,
)

from tests.unit.graph_task_unit_harness import (
    ESCALATION_GUIDANCE,
    CommandResult,
    UnitInvariantOracle,
    UnitRun,
    Verdict,
    drive,
    durable_event,
    member_delivery_payload,
    rejections,
    started_run,
    unit_routine,
)

S1_WORKER = "worker-s-01-t-01"
S1_VERIFIER = "verifier-s-01-t-01"
S1_CHECK = "check-s-01-t-01-auto_verify-lint"
S2_WORKER = "worker-s-02-t-02"
S1_ESCALATION = "escalate-worker-s-01-t-01"


def _run(
    *,
    steps: int = 2,
    revision_budget: int = 3,
    rubric: bool = True,
    checks: tuple[str, ...] = ("lint",),
) -> UnitRun:
    return started_run(
        steps=steps, revision_budget=revision_budget, rubric=rubric, checks=checks, oracle=True
    )


def _evaluate(run: UnitRun, verdicts: dict[str, Verdict]) -> None:
    leased = run.tick()
    assert sorted(leased) == sorted(verdicts), leased
    for node_id, verdict in verdicts.items():
        result = run.deliver(node_id, verdict=verdict)
        assert not rejections(result), [event.payload for event in rejections(result)]


def _submit_worker(run: UnitRun) -> None:
    assert run.tick() == [S1_WORKER]
    result = run.deliver(S1_WORKER)
    assert not rejections(result), [event.payload for event in rejections(result)]


def _s1_unit(run: UnitRun) -> TaskUnitFacts:
    return run.unit_for(S1_WORKER)


@pytest.mark.graph_qualification
@pytest.mark.parametrize(
    ("verdict", "classification"),
    [
        ("pass", "failed"),
        ("pass", "timeout"),
        ("pass", "environment_error"),
        ("pass", "tool_error"),
        ("pass", "tool_unavailable"),
        ("fail", "passed"),
        ("fail", "timeout"),
    ],
)
def test_check_rejects_contradictory_classification(verdict: Verdict, classification: str) -> None:
    run = _run(steps=1, rubric=False)
    _submit_worker(run)
    assert run.tick() == [S1_CHECK]
    lease = run.leases.pop(S1_CHECK)
    payload = member_delivery_payload(
        run.projection,
        S1_CHECK,
        lease,
        verdict=verdict,
        sequence=1,
        observed_graph_position=len(run.events) - 1,
    )
    record = payload["payload"]["output_records"][0]
    record["value"]["classification"] = classification

    result = run.command("submit_callback", payload)

    assert rejections(result), "check status must agree with its classification"
    assert not any(event.event_type == "output_record_accepted" for event in result.events)
    assert _s1_unit(run).unit.status == "open"


@pytest.mark.graph_qualification
@pytest.mark.parametrize("evaluator", ["check", "verifier"])
@pytest.mark.parametrize("verdict", ["pass", "fail"])
def test_evaluator_decides_candidate_with_distinct_record_id(
    evaluator: str, verdict: Verdict
) -> None:
    run = UnitRun(
        unit_routine(
            steps=1,
            rubric=evaluator == "verifier",
            checks=("lint",) if evaluator == "check" else (),
        )
    ).start()
    assert run.tick() == [S1_WORKER]
    lease = run.leases.pop(S1_WORKER)
    payload = member_delivery_payload(
        run.projection,
        S1_WORKER,
        lease,
        verdict="pass",
        sequence=1,
        observed_graph_position=len(run.events) - 1,
    )
    candidate_id = _s1_unit(run).unit.current_candidate_id
    payload["payload"]["output_records"][0]["record_id"] = "candidate-record-distinct"
    worker_result = run.command("submit_callback", payload)
    assert not rejections(worker_result)
    assert _s1_unit(run).latest_candidate_id == candidate_id
    assert _s1_unit(run).latest_candidate_record_id == "candidate-record-distinct"

    node_id = S1_CHECK if evaluator == "check" else S1_VERIFIER
    assert run.tick() == [node_id]
    result = run.deliver(node_id, verdict=verdict)
    assert not rejections(result), [event.payload for event in rejections(result)]
    evaluation = next(
        event.payload
        for event in result.events
        if event.event_type == "output_record_accepted"
        and event.payload.get("producer_node_id") == node_id
    )
    assert evaluation["candidate_id"] == candidate_id
    assert evaluation["candidate_record_id"] == "candidate-record-distinct"
    assert evaluation["candidate_record_ids"] == ["candidate-record-distinct"]
    assert any(
        event.event_type == ("task_unit_closed" if verdict == "pass" else "task_revision_opened")
        for event in result.events
    )
    unit = _s1_unit(run).unit
    assert (unit.status, unit.revision) == (("closed", 1) if verdict == "pass" else ("open", 2))
    if verdict == "fail":
        assert unit.revisions[0].source_record_ids == (evaluation["record_id"],)


@pytest.mark.graph_qualification
@pytest.mark.parametrize("evaluator", ["check", "verifier"])
def test_evaluator_rejects_stale_candidate_after_distinct_record_revision(evaluator: str) -> None:
    run = UnitRun(
        unit_routine(
            steps=1,
            rubric=evaluator == "verifier",
            checks=("lint",) if evaluator == "check" else (),
        )
    ).start()
    node_id = S1_CHECK if evaluator == "check" else S1_VERIFIER
    old_candidate_id = _s1_unit(run).unit.current_candidate_id
    assert run.tick() == [S1_WORKER]
    assert not rejections(run.deliver(S1_WORKER))
    assert run.tick() == [node_id]
    assert not rejections(run.deliver(node_id, verdict="fail"))
    assert _s1_unit(run).unit.revision == 2

    assert run.tick() == [S1_WORKER]
    lease = run.leases.pop(S1_WORKER)
    worker = member_delivery_payload(
        run.projection,
        S1_WORKER,
        lease,
        verdict="pass",
        sequence=2,
        observed_graph_position=len(run.events) - 1,
    )
    worker["payload"]["output_records"][0]["record_id"] = "candidate-record-revision-2"
    assert not rejections(run.command("submit_callback", worker))
    assert run.tick() == [node_id]
    bad = member_delivery_payload(
        run.projection,
        node_id,
        run.leases[node_id],
        verdict="pass",
        sequence=3,
        observed_graph_position=len(run.events) - 1,
    )
    record = bad["payload"]["output_records"][0]
    if evaluator == "check":
        record["candidate_record_ids"] = [old_candidate_id]
    else:
        record["candidate_id"] = old_candidate_id
    rejected = run.command("submit_callback", bad)
    assert rejections(rejected), rejected.events
    assert _s1_unit(run).unit.status == "open"
    assert not rejections(run.deliver(node_id, verdict="pass"))
    assert _s1_unit(run).unit.status == "closed"


def test_compile_declares_one_unit_per_task_only_when_enabled() -> None:
    routine = unit_routine()
    legacy = compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id="legacy")
    assert not [event for event in legacy if event.event_type == "task_unit_declared"]

    compiled = compile_routine(
        routine, FakeClock(), SequentialIdGenerator(), run_id="units", task_units=True
    )
    declared = [event.payload for event in compiled if event.event_type == "task_unit_declared"]
    assert [
        (payload["worker_node_id"], payload["evaluator_node_ids"], payload["revision_budget"])
        for payload in declared
    ] == [
        (S1_WORKER, [S1_VERIFIER, S1_CHECK], 3),
        (S2_WORKER, ["verifier-s-02-t-02", "check-s-02-t-02-auto_verify-lint"], 3),
    ]
    assert declared[0]["candidate_id_prefix"] == "candidate-s-01-t-01-"


def test_units_are_admitted_on_routines_with_a_planner_step() -> None:
    fixed = unit_routine(steps=1)
    routine = fixed.model_copy(
        update={"steps": [*fixed.steps, StepConfig(id="Plan", kind="planner", title="Plan")]}
    )
    compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id="legacy")
    validate_graph_routine(fixed, task_units=True)

    compiled = compile_routine(
        routine, FakeClock(), SequentialIdGenerator(), run_id="units", task_units=True
    )
    assert len([event for event in compiled if event.event_type == "task_unit_declared"]) == 1
    validate_graph_routine(routine, task_units=True)


def test_delivered_members_wait_in_submitted_not_completed() -> None:
    run = _run()
    _submit_worker(run)

    assert run.states()[S1_WORKER] == "submitted"
    assert run.tick() == [S1_CHECK, S1_VERIFIER]
    run.deliver(S1_CHECK, verdict="pass")

    assert run.states()[S1_CHECK] == "submitted"
    assert _s1_unit(run).unit.status == "open"


def test_failed_verdict_reopens_the_worker_on_its_previous_candidate() -> None:
    run = _run()
    _submit_worker(run)
    candidate_one_snapshot = _s1_unit(run).current_candidate_snapshot_id
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})

    unit = _s1_unit(run).unit
    assert (unit.status, unit.revision, unit.current_candidate_id) == (
        "open",
        2,
        "candidate-s-01-t-01-2",
    )
    assert unit.revisions[0].source_record_ids == (
        "verification-verifier-s-01-t-01-candidate-s-01-t-01-1",
    )
    assert {node: run.states()[node] for node in (S1_WORKER, S1_VERIFIER, S1_CHECK)} == {
        S1_WORKER: "planned",
        S1_VERIFIER: "planned",
        S1_CHECK: "planned",
    }

    assert run.tick() == [S1_WORKER]
    assert run.leases[S1_WORKER]["base_snapshot_id"] == candidate_one_snapshot
    kinds = node_kinds_view(run.projection)
    assert not [node for node, kind in kinds.items() if kind in {"planner", "gap_planner"}]


def test_a_third_revision_continues_from_the_second_candidate_not_the_first() -> None:
    # The policy reads the projection after the evaluators' verdicts. Those
    # verdicts must be reduced at their real positions, or the first
    # candidate's older verdict looks newest and the work of revision 2 is lost.
    run = _run(revision_budget=3)
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})
    _submit_worker(run)
    candidate_two_snapshot = _s1_unit(run).current_candidate_snapshot_id
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})

    assert _s1_unit(run).unit.revision == 3
    assert run.tick() == [S1_WORKER]
    assert candidate_two_snapshot is not None
    assert run.leases[S1_WORKER]["base_snapshot_id"] == candidate_two_snapshot


def test_next_step_starts_only_after_the_revision_passes() -> None:
    run = _run()
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})
    _submit_worker(run)
    assert S2_WORKER not in run.leases

    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "pass"})

    unit = _s1_unit(run)
    assert (unit.unit.status, unit.unit.accepted_candidate_id, unit.task_state) == (
        "closed",
        "candidate-s-01-t-01-2",
        "accepted",
    )
    assert {node: run.states()[node] for node in (S1_WORKER, S1_VERIFIER, S1_CHECK)} == {
        S1_WORKER: "completed",
        S1_VERIFIER: "completed",
        S1_CHECK: "completed",
    }
    assert run.tick() == [S2_WORKER]


def test_a_failed_check_alone_reopens_the_unit() -> None:
    run = _run()
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "fail", S1_VERIFIER: "pass"})

    unit = _s1_unit(run).unit
    assert unit.revision == 2
    assert unit.revisions[0].source_record_ids == (
        "check-result-check-s-01-t-01-auto_verify-lint-candidate-s-01-t-01-1",
    )
    assert run.tick() == [S1_WORKER]


def test_the_unit_waits_for_every_evaluator_before_deciding() -> None:
    run = _run()
    _submit_worker(run)
    assert run.tick() == [S1_CHECK, S1_VERIFIER]

    run.deliver(S1_VERIFIER, verdict="fail")
    assert _s1_unit(run).unit.revision == 1
    assert run.states()[S1_CHECK] == "running"
    assert run.tick() == []

    run.deliver(S1_CHECK, verdict="fail")
    unit = _s1_unit(run).unit
    assert unit.revision == 2
    assert set(unit.revisions[0].source_record_ids) == {
        "verification-verifier-s-01-t-01-candidate-s-01-t-01-1",
        "check-result-check-s-01-t-01-auto_verify-lint-candidate-s-01-t-01-1",
    }


def test_a_unit_left_delivered_and_undecided_is_named_as_an_i3_violation() -> None:
    # The kernel decides a unit in the command that completes it, so this
    # state needs a defect. Simulate one by moving the evaluators to
    # submitted outside apply_command, where no unit decision runs.
    run = started_run(steps=2, revision_budget=3)
    _submit_worker(run)
    template = next(e for e in reversed(run.events) if e.event_type == "node_state_changed")
    for node_id in (S1_CHECK, S1_VERIFIER):
        event = durable_event(
            template.model_copy(
                update={
                    "event_id": f"defect-{node_id}",
                    "payload": {"node_id": node_id, "new_state": "submitted", "trigger": "defect"},
                }
            ),
            len(run.events),
        )
        run.projection = reduce_event(run.projection, event)
        run.events.append(event)

    snapshot = project_graph_projection_snapshot(run.events, projection=run.projection)
    unit_id = _s1_unit(run).unit_id
    assert snapshot.undecided_units == {unit_id: f"{S1_WORKER} at revision 1"}
    outcome = project_graph_outcome(run.run_id, snapshot)
    assert outcome.blocked_reason == (
        f"{TASK_UNIT_UNDECIDED}: {unit_id} ({S1_WORKER} at revision 1)"
    )

    # A gate pending in the region is the legitimate wait for a delivered unit.
    created = next(e for e in run.events if e.event_type == "node_created")
    gate = durable_event(
        created.model_copy(
            update={
                "event_id": "gate-s-01",
                "payload": {
                    "node_id": "gate-s-01-t-01",
                    "kind": "gate",
                    "state": "planned",
                    "task_region_id": unit_id,
                },
            }
        ),
        len(run.events),
    )
    run.projection = reduce_event(run.projection, gate)
    run.events.append(gate)
    snapshot = project_graph_projection_snapshot(run.events, projection=run.projection)
    assert snapshot.undecided_units == {}


def test_exhausted_budget_holds_members_in_submitted_and_blocks_the_next_step() -> None:
    run = _run(revision_budget=2)
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})

    unit = _s1_unit(run).unit
    assert (unit.status, unit.revision) == ("escalating", 2)
    assert unit.exhausted_source_record_ids == (
        "verification-verifier-s-01-t-01-candidate-s-01-t-01-2",
    )
    assert {node: run.states()[node] for node in (S1_WORKER, S1_VERIFIER, S1_CHECK)} == {
        S1_WORKER: "submitted",
        S1_VERIFIER: "submitted",
        S1_CHECK: "submitted",
    }
    # Only the escalation planner runs; the next step stays blocked.
    assert run.tick() == [S1_ESCALATION]
    run.command("reconcile", {})
    kinds = node_kinds_view(run.projection)
    assert not [node for node, kind in kinds.items() if kind in {"planner", "gap_planner"}]
    assert S2_WORKER not in run.leases


def test_a_worker_cannot_deliver_another_revisions_candidate() -> None:
    run = _run()
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})
    assert run.tick() == [S1_WORKER]
    events_before = len(run.events)

    result = run.deliver(S1_WORKER, candidate_id="candidate-s-01-t-01-1")

    assert [event.event_type for event in result.events] == ["command_rejected"]
    assert "expects candidate candidate-s-01-t-01-2" in result.events[0].payload["reason"]
    assert len(run.events) == events_before + 1
    assert run.states()[S1_WORKER] == "running"


def test_a_task_without_evaluators_closes_as_soon_as_it_is_delivered() -> None:
    run = _run(rubric=False, checks=())
    _submit_worker(run)

    unit = _s1_unit(run).unit
    assert (unit.status, run.states()[S1_WORKER]) == ("closed", "completed")
    assert run.tick() == [S2_WORKER]


@pytest.mark.graph_qualification
@pytest.mark.parametrize("checks", [(), ("lint",)], ids=["no-evaluators", "check-only"])
def test_closed_unit_without_verifier_exposes_its_accepted_snapshot(
    checks: tuple[str, ...],
) -> None:
    run = _run(steps=1, rubric=False, checks=checks)
    _submit_worker(run)
    if checks:
        _evaluate(run, {S1_CHECK: "pass"})
    facts = _s1_unit(run)
    assert facts.unit.status == "closed"
    assert facts.task_state == "accepted"
    authority = task_region_snapshot_authority_view(run.projection)[facts.unit_id]
    assert authority.accepted_snapshot is not None
    assert authority.accepted_snapshot.candidate_id == facts.unit.accepted_candidate_id
    assert authority.accepted_snapshot.verification_outcome is None


def _fail_first_revision(run: UnitRun, node_id: str) -> Verdict:
    return "fail" if run.unit_for(node_id).unit.revision == 1 else "pass"


def test_every_unit_closes_when_each_fails_once_then_passes() -> None:
    run = _run(steps=3)
    drive(run, _fail_first_revision)

    assert [(facts.unit.status, facts.unit.revision) for facts in run.units().values()] == [
        ("closed", 2)
    ] * 3


def _deliver(run: UnitRun, node_id: str, **outcome: Any) -> CommandResult:
    result = run.deliver(node_id, **outcome)
    assert not rejections(result), [event.payload for event in rejections(result)]
    return result


def _crash(run: UnitRun, node_id: str, *, changed_paths: int = 0) -> None:
    """Crash a leased node; its retry is the same revision, from the same base."""
    attempts = node_attempts_view(run.projection).get(node_id, 1)
    base = run.leases[node_id]["base_snapshot_id"]
    revisions = {unit_id: facts.unit.revision for unit_id, facts in run.units().items()}
    results = run.crash(node_id, changed_paths=changed_paths)
    for result in results:
        assert not rejections(result), [event.payload for event in rejections(result)]
    recorded = {e.event_type for result in results for e in result.events}
    assert ("runner_boundary_manifest_recorded" in recorded) == bool(changed_paths)
    assert node_attempts_view(run.projection)[node_id] == attempts + 1
    assert {unit_id: facts.unit.revision for unit_id, facts in run.units().items()} == revisions
    run.tick()
    if node_id in run.leases:
        assert run.leases[node_id]["base_snapshot_id"] == base


def _assert_settled(run: UnitRun) -> None:
    """Each unit closed, or one is exhausted and everything after it never started."""
    units = sorted(run.units().values(), key=lambda facts: facts.unit.worker_node_id)
    statuses = [facts.unit.status for facts in units]
    if "exhausted" not in statuses:
        assert statuses == ["closed"] * len(statuses), statuses
        return
    exhausted_at = statuses.index("exhausted")
    assert statuses[:exhausted_at] == ["closed"] * exhausted_at
    for facts in units[exhausted_at + 1 :]:
        assert facts.unit.revision == 1
        assert facts.member_states[facts.unit.worker_node_id] == "planned"


def _progress(run: UnitRun) -> tuple[str, int, int]:
    unit = _s1_unit(run).unit
    return unit.status, unit.revision, unit.revision_budget


def _situation(run: UnitRun) -> tuple[object, ...]:
    """What decides the first unit's future; how it got here is left out."""
    facts = _s1_unit(run)
    attempts = node_attempts_view(run.projection)
    return (
        _progress(run),
        tuple(sorted(facts.member_states.items())),
        bool(facts.failing_record_ids),
        tuple((node_id, attempts.get(node_id, 1)) for node_id in sorted(run.leases)),
    )


def _outcomes(run: UnitRun) -> Iterator[Callable[[UnitRun], object]]:
    """Every way the next command can go, a passing delivery first."""
    kinds = node_kinds_view(run.projection)
    attempts = node_attempts_view(run.projection)
    for node_id in sorted(run.leases):
        yield partial(_deliver, node_id=node_id)
        if kinds[node_id] == "worker":
            yield partial(_deliver, node_id=node_id, incomplete_message="stopped early")
        else:
            yield partial(_deliver, node_id=node_id, verdict="fail")
        if attempts.get(node_id, 1) == 1:
            yield partial(_crash, node_id=node_id)
    yield lambda run: run.command("reconcile", {})


@pytest.mark.graph_qualification
@pytest.mark.parametrize("escalated", [False, True], ids=["until-escalation", "after-escalation"])
def test_every_outcome_from_every_reachable_unit_situation_is_decided(escalated: bool) -> None:
    """Explore one unit exhaustively, with the oracle after every command.

    Each distinct situation is expanded once with every outcome: pass, fail,
    incomplete delivery, a first crash per lease, and a reconcile. Passing
    from any situation on must release the next step or settle the run.
    """
    if escalated:
        start = _run(revision_budget=1)
        _exhaust_into_escalation(start)
        expected = {
            ("escalating", 1, 1),
            ("exhausted", 1, 1),
            ("open", 2, 3),
            ("open", 3, 3),
            ("exhausted", 3, 3),
            ("closed", 2, 3),
            ("closed", 3, 3),
        }
    else:
        start = _run(revision_budget=2)
        expected = {
            ("open", 1, 2),
            ("open", 2, 2),
            ("escalating", 2, 2),
            ("closed", 1, 2),
            ("closed", 2, 2),
        }
    start.tick()
    pending = [start]
    seen = {_situation(start)}
    reached = {_progress(start)}
    after_pass: dict[object, object] = {}
    while pending:
        run = pending.pop()
        here = _situation(run)
        for outcome in _outcomes(run):
            after = run.fork()
            outcome(after)
            if not after.leases:
                after.tick()
            there = _situation(after)
            after_pass.setdefault(here, there)
            if there in seen:
                continue
            seen.add(there)
            # Checked here too, so revisions that never end fail instead of hanging.
            assert _progress(after) in expected
            reached.add(_progress(after))
            if not after.leases:
                _assert_settled(after)
            elif after.leases.keys() == {S2_WORKER}:
                assert _s1_unit(after).unit.status == "closed"
            elif escalated or _s1_unit(after).unit.status != "escalating":
                pending.append(after)

    for situation in seen:
        for _ in seen:
            situation = after_pass.get(situation, situation)
        assert situation not in after_pass, f"passing never settles {situation}"
    assert reached == expected


# Long paths past the inline limits of a file state and of a crash manifest (defect 3).
LARGE_CHANGE = 22
LARGE_PARTIAL_CHANGE = 10


@cache
def _second_unit_started() -> UnitRun:
    run = _run(steps=3, revision_budget=3)
    run.tick()
    _deliver(run, S1_WORKER, changed_paths=LARGE_CHANGE)
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "pass"})
    return run


@pytest.mark.graph_qualification
def test_a_unit_survives_crashes_up_to_its_budget_with_changes_too_large_to_inline() -> None:
    """One fixed history, so these limits do not depend on the random draw below."""
    run = _second_unit_started().fork()
    while run.leases or run.tick():
        node_id = min(run.leases)
        while (
            node_attempts_view(run.projection).get(node_id, 1)
            < (project_node_max_attempts(run.projection)[node_id])
        ):
            _crash(run, node_id, changed_paths=LARGE_PARTIAL_CHANGE)
            assert node_id in run.leases
        is_worker = node_kinds_view(run.projection)[node_id] == "worker"
        result = _deliver(run, node_id, changed_paths=LARGE_CHANGE if is_worker else 0)
        recorded = {event.event_type for event in result.events}
        assert ("file_state_paths_recorded" in recorded) == is_worker
    _assert_settled(run)
    assert {facts.unit.status for facts in run.units().values()} == {"closed"}


@pytest.mark.graph_qualification
@settings(max_examples=5, deadline=None)
@given(data=st.data())
def test_random_histories_of_later_units_settle(data: st.DataObject) -> None:
    """Follow whole runs to their end, with the oracle after every command.

    The exhaustive test above decides one unit from each situation. This mixes
    what that leaves out: crashes until the crash budget is gone, changes too
    large to inline, and units that follow and precede others.
    """
    run = _second_unit_started().fork()
    while run.leases or run.tick():
        node_id = data.draw(st.sampled_from(sorted(run.leases)))
        kind = node_kinds_view(run.projection)[node_id]
        attempts = node_attempts_view(run.projection).get(node_id, 1)
        outcomes = ["pass", "incomplete" if kind == "worker" else "fail"]
        if attempts < project_node_max_attempts(run.projection)[node_id]:
            # Past the crash budget the node fails, which is not a unit outcome.
            outcomes.append("crash")
        outcome = data.draw(st.sampled_from(outcomes))
        large = data.draw(st.sampled_from([False, False, True]))
        if outcome == "crash":
            _crash(run, node_id, changed_paths=LARGE_PARTIAL_CHANGE if large else 0)
        elif kind == "worker":
            message = "stopped early" if outcome == "incomplete" else None
            result = _deliver(
                run,
                node_id,
                incomplete_message=message,
                changed_paths=LARGE_CHANGE if large else 0,
            )
            recorded = {event.event_type for event in result.events}
            assert ("file_state_paths_recorded" in recorded) == large
        else:
            _deliver(run, node_id, verdict=outcome)
    _assert_settled(run)


def test_an_incomplete_delivery_reopens_at_once_without_running_evaluators() -> None:
    run = _run()
    assert run.tick() == [S1_WORKER]
    result = run.deliver(S1_WORKER, incomplete_message="ran out of turns before the tests")
    assert not rejections(result)
    incomplete_snapshot = next(
        str(event.payload["snapshot_id"])
        for event in result.events
        if event.event_type == "file_state_accepted"
    )

    unit = _s1_unit(run).unit
    assert (unit.revision, unit.revisions[0].reason, unit.revisions[0].source_record_ids) == (
        2,
        "incomplete_submission",
        ("candidate-s-01-t-01-1",),
    )
    assert {node: run.states()[node] for node in (S1_WORKER, S1_VERIFIER, S1_CHECK)} == {
        S1_WORKER: "planned",
        S1_VERIFIER: "planned",
        S1_CHECK: "planned",
    }
    assert not [
        event
        for event in run.events
        if event.event_type == "input_bound"
        and event.payload["to_node_id"] in {S1_VERIFIER, S1_CHECK}
        and event.payload["to_port"] == "candidate_under_test"
    ]
    assert run.tick() == [S1_WORKER]
    assert run.leases[S1_WORKER]["base_snapshot_id"] == incomplete_snapshot


def test_incomplete_deliveries_exhaust_the_budget_like_failed_ones() -> None:
    run = _run(revision_budget=1)
    assert run.tick() == [S1_WORKER]
    run.deliver(S1_WORKER, incomplete_message="stopped early")

    unit = _s1_unit(run).unit
    assert (unit.status, unit.exhausted_source_record_ids) == (
        "escalating",
        ("candidate-s-01-t-01-1",),
    )
    assert run.states()[S1_WORKER] == "submitted"
    assert run.tick() == [S1_ESCALATION]


def test_unit_members_get_the_crash_budget_and_the_unit_gets_the_revision_budget() -> None:
    routine = unit_routine(steps=1, revision_budget=5)

    def max_attempts(task_units: bool) -> dict[str, object]:
        events = compile_routine(
            routine, FakeClock(), SequentialIdGenerator(), run_id="budgets", task_units=task_units
        )
        return {
            str(event.payload["node_id"]): event.payload.get("max_attempts")
            for event in events
            if event.event_type == "node_created"
            and event.payload.get("kind") in {"worker", "verifier", "check"}
        }

    assert set(max_attempts(task_units=True).values()) == {3}
    assert set(max_attempts(task_units=False).values()) == {5}
    declared = next(
        event.payload
        for event in compile_routine(
            routine, FakeClock(), SequentialIdGenerator(), run_id="budgets", task_units=True
        )
        if event.event_type == "task_unit_declared"
    )
    assert (declared["revision_budget"], declared["crash_budget"]) == (5, 3)


def test_a_revision_starts_with_a_fresh_crash_budget() -> None:
    """Two crashes in each of two revisions fit a crash budget of three."""
    run = _run()

    for verdict in ("fail", "pass"):
        assert node_attempts_view(run.projection)[S1_WORKER] == 1
        for _ in range(2):
            assert run.tick() == [S1_WORKER]
            assert not any(rejections(result) for result in run.crash(S1_WORKER))
        _submit_worker(run)
        _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: verdict})

    unit = _s1_unit(run).unit
    assert (unit.status, unit.revision) == ("closed", 2)


def _blocked_reason(run: UnitRun) -> str | None:
    return project_graph_outcome(
        run.run_id, project_graph_projection_snapshot([], projection=run.projection)
    ).blocked_reason


def _two_builders_in_one_step() -> UnitRun:
    routine = unit_routine(checks=())
    first, second = routine.steps
    step = first.model_copy(update={"tasks": [*first.tasks, *second.tasks]})
    run = UnitRun(routine.model_copy(update={"steps": [step]}))
    run.after_command.append(UnitInvariantOracle())
    return run.start()


def test_a_builder_that_stops_making_progress_is_paused_and_keeps_the_worktree() -> None:
    """Saved work permits one unchanged return in a revision; the next one pauses.

    The unfinished build owns the worktree, so the other builder of its step
    does not start, neither between its executions nor while it is paused.
    """
    run = _two_builders_in_one_step()

    for changed_paths in (1, 0, 1, 0):
        assert run.states()[S1_WORKER] != "suspended"
        assert run.tick() == [S1_WORKER]
        assert not rejections(run.checkpoint(S1_WORKER, changed_paths=changed_paths))

    assert run.states()[S1_WORKER] == "suspended"
    assert run.tick() == []
    assert _blocked_reason(run) == (
        f"task_builder_paused: {S1_WORKER} "
        "(Builder ended without submitting. Work was saved in a checkpoint.)"
    )

    for command in ("pause", "pause", "resume", "resume"):
        assert not rejections(run.command(command, {}))
    _submit_worker(run)
    unit = _s1_unit(run).unit
    assert unit.revision == 1
    assert [saved.paused for saved in unit.builder_checkpoints] == [False, False, False, True]
    assert run.tick() == ["verifier-s-01-t-01"]
    assert not rejections(run.deliver("verifier-s-01-t-01"))
    assert run.tick() == ["worker-s-01-t-02"]


def test_a_builder_that_returns_without_any_work_is_paused_at_once() -> None:
    run = _run()
    assert run.tick() == [S1_WORKER]

    assert not rejections(run.checkpoint(S1_WORKER))

    assert run.states()[S1_WORKER] == "suspended"


def test_an_operator_pause_saves_the_build_and_resumes_its_revision() -> None:
    run = _run()
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "pass", S1_VERIFIER: "fail"})
    assert run.tick() == [S1_WORKER]

    saved = run.checkpoint(S1_WORKER, changed_paths=1, reason="operator_pause")
    assert not rejections(saved)
    assert run.states()[S1_WORKER] == "suspended"
    for command in ("pause", "resume", "resume"):
        assert not rejections(run.command(command, {}))

    (lease,) = [
        event.payload
        for event in run.command("schedule_tick", {"max_grants": 1, "lease_seconds": 600}).events
        if event.event_type == "lease_granted"
    ]
    assert lease["node_id"] == S1_WORKER
    assert lease["base_snapshot_id"] == saved.events[0].payload["snapshot_id"]
    unit = _s1_unit(run).unit
    assert (unit.status, unit.revision) == ("open", 2)


def _exhaust_first_unit(run: UnitRun) -> None:
    """Spend the unit's revisions, then let its escalation planner hand it over."""
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "fail", S1_VERIFIER: "fail"})
    assert run.tick() == [S1_ESCALATION]
    assert not rejections(run.deliver(S1_ESCALATION, verdict="fail"))
    assert _s1_unit(run).unit.status == "exhausted"


def test_an_operator_extension_reopens_the_unit_with_more_revisions_and_guidance() -> None:
    run = _run(revision_budget=1)
    _exhaust_first_unit(run)

    result = run.command(
        "resolve_task_unit",
        {
            "unit_id": _s1_unit(run).unit_id,
            "action": "extend",
            "budget_extension": 2,
            "guidance": "Fix lint first, then the verifier finding.",
            "decider": "peter",
        },
    )

    assert not rejections(result)
    unit = _s1_unit(run).unit
    assert (unit.status, unit.revision, unit.revision_budget) == ("open", 2, 3)
    assert unit.revisions[-1].reason == "operator"
    # Both failing evaluations, then the escalation planner's plan.
    assert len(unit.revisions[-1].source_record_ids) == 3
    assert unit.revisions[-1].source_record_ids[-1].startswith("escalation-plan-")
    assert unit.directives[0].guidance == "Fix lint first, then the verifier finding."
    assert run.tick() == [S1_WORKER]


@pytest.mark.graph_qualification
def test_an_operator_acceptance_closes_the_unit_and_releases_the_next_step() -> None:
    run = _run(revision_budget=1)
    _exhaust_first_unit(run)

    result = run.command(
        "resolve_task_unit",
        {
            "unit_id": _s1_unit(run).unit_id,
            "action": "accept",
            "reason": "lint rule is wrong for this repo",
            "decider": "peter",
        },
    )

    assert not rejections(result)
    facts = _s1_unit(run)
    assert (facts.unit.status, facts.unit.accepted_by_operator, facts.task_state) == (
        "closed",
        True,
        "accepted",
    )
    authority = task_region_snapshot_authority_view(run.projection)[facts.unit_id]
    assert authority.accepted_snapshot is not None
    assert authority.accepted_snapshot.candidate_id == facts.unit.accepted_candidate_id
    assert authority.accepted_snapshot.verification_outcome == "failed"
    observer = "planner-after-operator-acceptance"
    patch = apply_command(
        run.projection,
        run.events,
        "submit_patch",
        {
            "patch_id": "operator-accepted-successor",
            "base_graph_position": len(run.events) - 1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": observer,
                        "kind": "planner",
                        "role": "planner",
                        "state": "planned",
                        "base_snapshot_selection": "latest_accepted",
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": "operator-successor-routine-snapshot",
                    "from_node_id": "routine-snapshot",
                    "from_port": "snapshot",
                    "to_node_id": observer,
                    "to_port": "routine_snapshot",
                    "accepted_record_selector": {
                        "record_type": "routine_snapshot",
                        "schema": "RoutineSnapshot",
                    },
                },
            ],
        },
        PatchCommandContext(
            run_id=run.run_id,
            current_graph_position=len(run.events) - 1,
            proposed_by_node_id="planner-operator-test",
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        run.clock,
        run.ids,
    )
    assert patch[0].event_type == "graph_patch_accepted", str(patch[0].payload)
    for patch_event in patch:
        patch_event = durable_event(patch_event, len(run.events))
        run.projection = reduce_event(run.projection, patch_event, enforce_relationships=True)
        run.events.append(patch_event)
    assert {node: run.states()[node] for node in (S1_WORKER, S1_VERIFIER, S1_CHECK)} == {
        S1_WORKER: "completed",
        S1_VERIFIER: "completed",
        S1_CHECK: "completed",
    }
    assert set(run.tick()) == {S2_WORKER, observer}
    assert run.leases[observer]["base_snapshot_id"] == authority.accepted_snapshot.snapshot_id
    assert not [
        blocker
        for blocker in project_final_invariant_blockers(run.events, projection=run.projection)
        if blocker.get("task_region_id") == facts.unit_id
    ]


def test_only_an_exhausted_unit_can_be_resolved() -> None:
    run = _run()
    _submit_worker(run)

    result = run.command(
        "resolve_task_unit",
        {"unit_id": _s1_unit(run).unit_id, "action": "accept", "decider": "peter"},
    )

    assert [event.event_type for event in result.events] == ["command_rejected"]
    assert "not exhausted" in result.events[0].payload["reason"]


def test_an_exhausted_unit_blocks_the_run_with_a_typed_reason() -> None:
    run = _run(revision_budget=1)
    _exhaust_first_unit(run)

    outcome = project_graph_outcome(
        run.run_id, project_graph_projection_snapshot(run.events, projection=run.projection)
    )

    assert outcome.blocked_reason is not None
    assert outcome.blocked_reason.startswith(f"{TASK_REVISION_EXHAUSTED}: {_s1_unit(run).unit_id}")


def _exhaust_into_escalation(run: UnitRun) -> None:
    _submit_worker(run)
    _evaluate(run, {S1_CHECK: "fail", S1_VERIFIER: "fail"})
    assert _s1_unit(run).unit.status == "escalating"


def test_exhaustion_hands_the_unit_to_its_escalation_planner_first() -> None:
    run = _run(revision_budget=1)
    _exhaust_into_escalation(run)

    unit = _s1_unit(run).unit
    assert unit.escalation_node_id == S1_ESCALATION
    node = node_payload_view(run.projection, S1_ESCALATION) or {}
    assert (node.get("kind"), node.get("role"), node.get("task_region_id")) == (
        "oversight",
        "escalation_planner",
        None,
    )
    # No routine snapshot binding: that would make the planner a decision-v1
    # target. It reads the latest candidate's files instead.
    assert node["inputs"] == []
    assert S1_ESCALATION not in input_bindings_view(run.projection)
    candidate_snapshot = _s1_unit(run).current_candidate_snapshot_id
    assert run.tick() == [S1_ESCALATION]
    assert candidate_snapshot is not None
    assert run.leases[S1_ESCALATION]["base_snapshot_id"] == candidate_snapshot


def test_an_escalation_retry_reopens_with_two_more_attempts_and_its_guidance() -> None:
    run = _run(revision_budget=1)
    _exhaust_into_escalation(run)
    assert run.tick() == [S1_ESCALATION]

    assert not rejections(run.deliver(S1_ESCALATION, verdict="pass"))

    unit = _s1_unit(run).unit
    assert (unit.status, unit.revision, unit.revision_budget) == ("open", 2, 3)
    assert unit.revisions[-1].reason == "escalation_directive"
    assert [(d.source, d.budget_extension, d.guidance) for d in unit.directives] == [
        ("escalation_planner", 2, ESCALATION_GUIDANCE)
    ]
    assert run.tick() == [S1_WORKER]


def test_a_unit_escalates_only_once() -> None:
    run = _run(revision_budget=1)
    _exhaust_into_escalation(run)
    assert run.tick() == [S1_ESCALATION]
    run.deliver(S1_ESCALATION, verdict="pass")
    for _ in range(2):
        _submit_worker(run)
        _evaluate(run, {S1_CHECK: "fail", S1_VERIFIER: "fail"})

    unit = _s1_unit(run).unit
    assert (unit.status, unit.revision, unit.revision_budget) == ("exhausted", 3, 3)
    assert unit.escalation_node_id == S1_ESCALATION
    assert run.tick() == []


def test_a_failed_escalation_planner_hands_the_unit_to_the_operator() -> None:
    run = _run(revision_budget=1)
    _exhaust_into_escalation(run)
    assert run.tick() == [S1_ESCALATION]
    lease = run.leases.pop(S1_ESCALATION)

    run.command(
        "submit_callback",
        {
            "node_id": S1_ESCALATION,
            "execution_id": lease["execution_id"],
            "lease_id": lease["lease_id"],
            "lease_generation": lease["generation"],
            "base_snapshot_id": lease["base_snapshot_id"],
            "observed_graph_position": len(run.events) - 1,
            "idempotency_key": "escalation-failed",
            "payload_hash": "escalation-failed",
            "new_state": "failed",
            "complete_node": True,
        },
    )

    assert run.states()[S1_ESCALATION] == "failed"
    assert _s1_unit(run).unit.status == "exhausted"
