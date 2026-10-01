"""Graph ownership labels shared by history and both activity transports."""

from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from orchestrator.config import RoutineConfig


class GraphRunLabels(BaseModel):
    model_config = ConfigDict(frozen=True)
    steps: dict[str, str] = {}
    tasks: dict[tuple[str, str], str] = {}

    def titles(self, payload: dict[str, Any]) -> tuple[str | None, str | None]:
        step_id, task_id = payload.get("step_id"), payload.get("task_id")
        if isinstance(step_id, str):
            return (
                self.tasks.get((step_id, task_id)) if isinstance(task_id, str) else None
            ), self.steps.get(step_id)
        # Some runner output facts identify only a task. Resolve only when the
        # routine contains exactly one owner; never collapse duplicate IDs.
        candidates = [
            (step, title) for (step, task), title in self.tasks.items() if task == task_id
        ]
        if len(candidates) == 1:
            step_id, title = candidates[0]
            return title, self.steps.get(step_id)
        return None, None


def graph_run_labels(embedded: dict[str, Any] | None) -> GraphRunLabels:
    if embedded is None:
        return GraphRunLabels()
    try:
        routine = RoutineConfig.model_validate(embedded)
    except ValidationError:
        return GraphRunLabels()
    return GraphRunLabels(
        steps={step.id: step.title or step.id for step in routine.steps},
        tasks={
            (step.id, task.id): task.title or task.id
            for step in routine.steps
            for task in step.tasks
        },
    )
