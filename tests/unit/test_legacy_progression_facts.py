"""Accepted progression snapshots retain their meaning after subsequent decisions."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchestrator.config import RoutineConfig, RunStatus
from orchestrator.state import Run, StepState, TaskState
from orchestrator.workflow import StepDecisionContext, StepRepeated, decide_step_progression
from scripts.check_transition_ownership_boundaries import check_transition_ownership_boundaries


def test_repeat_fact_precedes_conditional_skip_without_sharing_mutable_copies() -> None:
    routine = RoutineConfig.model_validate(
        {
            "id": "r",
            "name": "Repeat",
            "steps": [
                {
                    "id": "s",
                    "title": "Step",
                    "condition": {
                        "repeat_for": "item in context.items",
                        "when": "{{item}} == 'two'",
                    },
                    "tasks": [{"id": "t", "title": "Task", "task_context": "Task"}],
                }
            ],
        }
    )
    run = Run(
        id="run",
        repo_name="repo",
        status=RunStatus.ACTIVE,
        steps=[
            StepState(id="step", config_id="s", tasks=[TaskState(id="task", config_id="t")]),
        ],
    )
    context = StepDecisionContext(
        now=datetime(2026, 9, 26, tzinfo=UTC),
        identity_seed="repeat",
        run_config={"items": ["one", "two"]},
    )
    decision = decide_step_progression(run, routine, context)
    assert decision == decide_step_progression(run, routine, context)
    fact = decision.events[0]
    assert isinstance(fact, StepRepeated)
    assert decision.run.steps[0].skipped
    assert not fact.copies[0].skipped
    assert not fact.copies[0].completed
    snapshot = fact.model_dump_json()
    decision.run.steps[0].tasks[0].title = "later mutation"
    assert fact.model_dump_json() == snapshot
    assert run.steps[0].id == "step"
    assert len(run.steps) == 1


@pytest.mark.parametrize("event_name", ["StepRepeated", "RunStepAdvanced"])
def test_route_cannot_produce_progression_fact(tmp_path: Path, event_name: str) -> None:
    route = tmp_path / "src/orchestrator/api/routers/probe.py"
    route.parent.mkdir(parents=True)
    route.write_text(f"def bypass():\n    return {event_name}(run_id='r')\n")
    violations = check_transition_ownership_boundaries(tmp_path)
    assert any(violation.code == "unauthorized-transition-producer" for violation in violations)
