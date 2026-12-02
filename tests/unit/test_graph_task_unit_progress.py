"""Run summaries show a task unit's own phase and attempt N of M.

The region's task state cannot: it reads `needs_revision` while a later
revision builds, and `pending` while the evaluators judge a submission.
"""

from __future__ import annotations

from typing import Any

from orchestrator.api import graph_step_summaries
from orchestrator.graph import project_task_states, task_unit_progress_view
from orchestrator.graph_runtime import GraphTaskUnitProgressValue

from tests.unit.graph_task_unit_harness import UnitRun, Verdict, rejections, unit_routine

WORKER = "worker-s-01-t-01"
VERIFIER = "verifier-s-01-t-01"
CHECK = "check-s-01-t-01-auto_verify-lint"
ESCALATION = "escalate-worker-s-01-t-01"


def _progress(run: UnitRun) -> dict[str, Any]:
    (unit,) = task_unit_progress_view(run.projection)
    return unit


def _phase(run: UnitRun) -> tuple[str, int, int]:
    unit = _progress(run)
    return unit["phase"], unit["revision"], unit["revision_budget"]


def _evaluate(run: UnitRun, verifier: Verdict) -> None:
    assert run.tick() == [CHECK, VERIFIER]
    assert not rejections(run.deliver(CHECK, verdict="pass"))
    assert not rejections(run.deliver(VERIFIER, verdict=verifier))


def _summary(run: UnitRun) -> Any:
    (step,) = graph_step_summaries(
        run.routine,
        task_states=dict(project_task_states(run.events)),
        node_states={},
        pending_actions=[],
        run_status="active",
        unit_progress={
            unit["unit_id"]: GraphTaskUnitProgressValue.model_validate(unit)
            for unit in task_unit_progress_view(run.projection)
        },
    )
    (task,) = step.tasks
    return task


def test_a_unit_reads_building_then_verifying_then_revising_then_completed() -> None:
    run = UnitRun(unit_routine(steps=1, revision_budget=3)).start()
    assert _phase(run) == ("pending", 1, 3)

    assert run.tick() == [WORKER]
    assert _phase(run) == ("building", 1, 3)
    assert not rejections(run.deliver(WORKER))
    assert _phase(run) == ("verifying", 1, 3)

    _evaluate(run, "fail")
    # The region reads needs_revision; the unit is building its second attempt.
    assert set(project_task_states(run.events).values()) == {"needs_revision"}
    assert _phase(run) == ("building", 2, 3)
    assert _progress(run)["attempts"] == [{"attempt_num": 1, "outcome": "revision_needed"}]

    assert run.tick() == [WORKER]
    assert not rejections(run.deliver(WORKER))
    _evaluate(run, "pass")
    assert _phase(run) == ("completed", 2, 3)
    assert _progress(run)["attempts"] == [
        {"attempt_num": 1, "outcome": "revision_needed"},
        {"attempt_num": 2, "outcome": "passed"},
    ]


def test_an_incomplete_attempt_is_reported_as_incomplete() -> None:
    run = UnitRun(unit_routine(steps=1, revision_budget=3)).start()
    assert run.tick() == [WORKER]
    assert not rejections(run.deliver(WORKER, incomplete_message="ran out of turns"))

    assert _phase(run) == ("building", 2, 3)
    assert _progress(run)["attempts"] == [{"attempt_num": 1, "outcome": "incomplete"}]


def test_an_exhausted_unit_reads_recovering_then_awaiting_the_operator() -> None:
    run = UnitRun(unit_routine(steps=1, revision_budget=1)).start()
    assert run.tick() == [WORKER]
    assert not rejections(run.deliver(WORKER))
    _evaluate(run, "fail")
    assert _phase(run) == ("recovering", 1, 1)

    assert run.tick() == [ESCALATION]
    assert not rejections(run.deliver(ESCALATION, verdict="fail"))
    assert _phase(run) == ("pending_user_action", 1, 1)
    assert _progress(run)["attempts"] == [{"attempt_num": 1, "outcome": "failed"}]


def test_the_presenter_shows_the_units_attempt_not_the_regions_state() -> None:
    run = UnitRun(unit_routine(steps=1, revision_budget=3)).start()
    assert run.tick() == [WORKER]
    assert not rejections(run.deliver(WORKER))
    _evaluate(run, "fail")

    task = _summary(run)

    assert task.graph_state == "needs_revision"
    assert (task.status, task.current_attempt, task.max_attempts) == ("building", 2, 3)
    assert task.graph_disposition == "revising"
    assert task.graph_progress_available is True
    assert [(a.attempt_num, a.outcome) for a in task.attempts_summary] == [(1, "revision_needed")]


def test_regions_without_a_unit_keep_the_task_state_mapping() -> None:
    run = UnitRun(unit_routine(steps=1, revision_budget=3), task_units=False).start()
    assert run.tick() == [WORKER]
    assert not rejections(run.deliver(WORKER))
    _evaluate(run, "fail")

    assert task_unit_progress_view(run.projection) == []
    task = _summary(run)
    assert (task.status, task.graph_disposition) == ("failed", None)
