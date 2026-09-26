"""Pure recovery rewind policy for legacy task and step facts."""

from datetime import datetime, timezone

from orchestrator.config import RunStatus, TaskStatus
from orchestrator.state.models import Attempt, Run, StepState, TaskState
from orchestrator.workflow import RecoverToTaskContext, decide_recover_to_task


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _failed_run() -> Run:
    return Run(
        id="run-1",
        repo_name="proj",
        source_branch="main",
        status=RunStatus.FAILED,
        current_step_index=1,
        steps=[
            StepState(
                id="step-1",
                config_id="S1",
                completed=True,
                tasks=[
                    TaskState(
                        id="target",
                        config_id="T1",
                        status=TaskStatus.FAILED,
                        attempts=[Attempt(id="old-attempt", attempt_num=1, started_at=NOW)],
                        current_attempt=1,
                    )
                ],
            ),
            StepState(
                id="step-2",
                config_id="S2",
                completed=True,
                tasks=[TaskState(id="downstream", config_id="T2", status=TaskStatus.COMPLETED)],
            ),
        ],
    )


def test_recover_to_task_is_pure_and_emits_matching_rewind_facts() -> None:
    run = _failed_run()
    original = run.model_copy(deep=True)
    context = RecoverToTaskContext(
        now=NOW,
        new_attempt_id="new-attempt",
        additional_attempts=2,
        guidance="Try another approach",
    )

    first = decide_recover_to_task(run, "target", context)
    second = decide_recover_to_task(run, "target", context)

    assert first == second
    assert first.accepted
    assert run == original
    assert first.run.status == RunStatus.FAILED  # run lifecycle remains a separate authority
    assert first.run.current_step_index == 0
    assert first.run.steps[0].tasks[0].status == TaskStatus.BUILDING
    assert first.run.steps[0].tasks[0].attempts[-1].id == "new-attempt"
    assert first.run.steps[0].tasks[0].max_attempts == 5
    assert first.run.steps[1].tasks[0].status == TaskStatus.PENDING
    assert all(not step.completed for step in first.run.steps)
    assert [event.event_type for event in first.events] == [
        "run_step_backward",
        "task_reverted",
        "task_reverted",
    ]


def test_recover_to_task_rejects_non_recoverable_run() -> None:
    run = _failed_run()
    run.status = RunStatus.COMPLETED
    original = run.model_copy(deep=True)

    decision = decide_recover_to_task(
        run,
        "target",
        RecoverToTaskContext(now=NOW, new_attempt_id="new-attempt"),
    )

    assert not decision.accepted
    assert not decision.events
    assert run == original
