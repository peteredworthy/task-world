"""Pure legacy step progression decision behavior."""

from datetime import datetime, timezone

import pytest

from orchestrator.config import RunStatus, TaskStatus
from orchestrator.state.models import Run, StepState, TaskState
from orchestrator.workflow import (
    LegacyRunAction,
    StepDecisionContext,
    StepFailureDisposition,
    decide_run_completion,
    decide_step_rewind,
    decide_step_progression,
)


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_step_progression_does_not_mutate_input_and_is_repeatable() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S1",
                tasks=[TaskState(id="task-1", config_id="T1", status=TaskStatus.COMPLETED)],
            ),
            StepState(
                id="step-2",
                config_id="S2",
                tasks=[TaskState(id="task-2", config_id="T2", status=TaskStatus.PENDING)],
            ),
        ],
    )
    original = run.model_copy(deep=True)
    context = StepDecisionContext(now=NOW, identity_seed="decision-1")

    first = decide_step_progression(run, None, context)
    second = decide_step_progression(run, None, context)

    assert first == second
    assert first.changed
    assert first.run.steps[0].completed
    assert first.run.current_step_index == 1
    assert run == original


def test_run_completion_intent_requires_finished_steps() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S1",
                tasks=[TaskState(id="task-1", config_id="T1", status=TaskStatus.PENDING)],
            )
        ],
    )

    assert decide_run_completion(run).action is None
    assert run.status == RunStatus.ACTIVE
    run.steps[0].tasks[0].status = TaskStatus.COMPLETED
    run.steps[0].completed = True
    assert decide_run_completion(run).action == LegacyRunAction.COMPLETE
    assert run.status == RunStatus.ACTIVE


@pytest.mark.parametrize(
    ("disposition", "expected_action"),
    [
        (StepFailureDisposition.FAIL_RUN, LegacyRunAction.FAIL),
        (StepFailureDisposition.PAUSE_FOR_INTERVENTION, LegacyRunAction.PAUSE),
    ],
)
def test_failed_step_progression_uses_explicit_failure_disposition(
    disposition: StepFailureDisposition, expected_action: LegacyRunAction
) -> None:
    run = Run(
        id="failed-run",
        repo_name="proj",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S1",
                tasks=[TaskState(id="task-1", config_id="T1", status=TaskStatus.FAILED)],
            )
        ],
    )

    decision = decide_step_progression(
        run,
        None,
        StepDecisionContext(
            now=NOW,
            identity_seed="failed-step",
            failure_reason="fan_out_child_failed",
            failure_disposition=disposition,
        ),
    )

    assert decision.run_action == expected_action
    assert decision.run_reason == "fan_out_child_failed"
    assert decision.run.status == RunStatus.ACTIVE


def test_run_completion_rejects_empty_or_inconsistent_completed_steps() -> None:
    empty = Run(id="empty", repo_name="proj", source_branch="main", status=RunStatus.ACTIVE)
    assert decide_run_completion(empty).action is None

    inconsistent = Run(
        id="run-1",
        repo_name="proj",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S1",
                completed=True,
                tasks=[TaskState(id="task-1", config_id="T1", status=TaskStatus.PENDING)],
            )
        ],
    )
    assert decide_run_completion(inconsistent).action is None

    inconsistent.steps[0].skipped = True
    assert decide_run_completion(inconsistent).action == LegacyRunAction.COMPLETE

    aggregated = Run(
        id="aggregated",
        repo_name="proj",
        source_branch="main",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(
                id="step-1",
                config_id="S1",
                completed=True,
                tasks=[
                    TaskState(id="parent", config_id="P", status=TaskStatus.COMPLETED),
                    TaskState(
                        id="child",
                        config_id="C",
                        parent_task_id="parent",
                        status=TaskStatus.FAILED,
                    ),
                ],
            )
        ],
    )
    assert decide_run_completion(aggregated).action == LegacyRunAction.FAIL


def test_rewind_is_pure_and_rejects_terminal_run() -> None:
    run = Run(
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.COMPLETED,
        current_step_index=1,
        steps=[
            StepState(id="step-1", config_id="S1", completed=True),
            StepState(id="step-2", config_id="S2", completed=True),
        ],
    )
    original = run.model_copy(deep=True)

    rejected = decide_step_rewind(run, 0, "redo", NOW)

    assert not rejected.accepted
    assert rejected.event is None
    assert run == original

    run.status = RunStatus.ACTIVE
    accepted = decide_step_rewind(run, 0, "redo", NOW)
    assert accepted.accepted
    assert accepted.run.current_step_index == 0
    assert accepted.event is not None
    assert accepted.event.from_step_index == 1
    assert run.current_step_index == 1
