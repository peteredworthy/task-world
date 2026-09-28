"""Graph-derived step and task summaries for the existing run API shape."""

import re
from typing import Any

from orchestrator.api.schemas.runs import GradeSummaryItem, StepSummary, TaskSummary
from orchestrator.config import GateType, RoutineConfig


def _task_status(state: str | None) -> str:
    return {
        "accepted": "completed",
        "in_progress": "building",
        "needs_revision": "failed",
        "blocked_invalid_test": "failed",
        "blocked_environment": "failed",
    }.get(state or "", "pending")


def _planner_node_id(step_id: str) -> str:
    stem = re.sub(r"[^a-zA-Z0-9_.-]+", "-", step_id.strip()).strip("-._").lower()
    return f"planner-{stem or 'item'}"


def graph_step_summaries(
    routine: RoutineConfig | None,
    *,
    task_states: dict[str, str],
    node_states: dict[str, str],
    pending_actions: list[dict[str, Any]],
    run_status: str,
) -> list[StepSummary]:
    """Present routine structure with status sourced from graph projections."""
    if routine is None:
        return []
    pending_task_ids = {
        action["task_id"]
        for action in pending_actions
        if action.get("action_type") == "clarification" and isinstance(action.get("task_id"), str)
    }
    steps: list[StepSummary] = []
    known_regions: set[str] = set()
    for step in routine.steps:
        tasks: list[TaskSummary] = []
        for task in step.tasks:
            region_id = f"{step.id}/{task.id}"
            known_regions.add(region_id)
            tasks.append(
                TaskSummary(
                    id=task.id,
                    config_id=task.id,
                    title=task.title,
                    status=_task_status(task_states.get(region_id)),
                    current_attempt=0,
                    max_attempts=task.retry.max_attempts,
                    grade_summary=[
                        GradeSummaryItem(priority=requirement.priority.value)
                        for requirement in task.requirements
                    ],
                    pending_action_type=("clarification" if task.id in pending_task_ids else None),
                )
            )
        planner_completed = step.kind == "planner" and node_states.get(
            _planner_node_id(step.id)
        ) in {"completed", "accepted"}
        completed = (
            run_status == "completed"
            or planner_completed
            or (bool(tasks) and all(task.status == "completed" for task in tasks))
        )
        has_gate = step.gate is not None and step.gate.type == GateType.HUMAN_APPROVAL
        steps.append(
            StepSummary(
                id=step.id,
                config_id=step.id,
                title=step.title or step.id,
                completed=completed,
                tasks=tasks,
                has_approval_gate=has_gate,
                approval_status="approved"
                if has_gate and completed
                else "pending"
                if has_gate
                else None,
            )
        )

    dynamic_regions = sorted(set(task_states) - known_regions)
    if dynamic_regions:
        by_step = {step.config_id: step for step in steps}
        planner = next((step for step in routine.steps if step.kind == "planner"), None)
        for region_id in dynamic_regions:
            step_id = region_id.split("/", 1)[0]
            target = by_step.get(step_id)
            if target is None and planner is not None:
                target = by_step[planner.id]
            if target is None:
                target = by_step.get("graph-generated")
                if target is None:
                    target = StepSummary(
                        id="graph-generated",
                        config_id="graph-generated",
                        title="Graph tasks",
                        completed=False,
                        tasks=[],
                    )
                    steps.append(target)
                    by_step[target.config_id] = target
            task_id = region_id.rsplit("/", 1)[-1]
            target.tasks.append(
                TaskSummary(
                    id=task_id,
                    config_id=task_id,
                    title=task_id,
                    status=_task_status(task_states[region_id]),
                    current_attempt=0,
                    max_attempts=1,
                    pending_action_type=("clarification" if task_id in pending_task_ids else None),
                )
            )
        steps = [
            step.model_copy(
                update={"completed": all(task.status == "completed" for task in step.tasks)}
            )
            if step.tasks and run_status != "completed"
            else step
            for step in steps
        ]
    return steps
