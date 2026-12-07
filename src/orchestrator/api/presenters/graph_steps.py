"""Graph-derived step and task summaries for the existing run API shape."""

from typing import Any

from orchestrator.api.schemas.runs import AttemptOutcome, GradeSummaryItem, StepSummary, TaskSummary
from orchestrator.config import GateType, RoutineConfig, TaskStatus
from orchestrator.graph import step_graph_node_id, task_region_id
from orchestrator.graph_runtime import GraphTaskProgressValue, GraphTaskUnitProgressValue


def _task_status(state: str | None) -> str:
    return {
        "accepted": "completed",
        "in_progress": "building",
        "needs_revision": "failed",
        "blocked_invalid_test": "failed",
        "blocked_environment": "failed",
    }.get(state or "", "pending")


def _task_progress_fields(
    region_id: str,
    step_id: str,
    task_id: str,
    state: str | None,
    progress: GraphTaskProgressValue | None,
    pending_actions: list[dict[str, Any]],
    available_actions: list[str] | None,
    fallback_max_attempts: int | None,
    unit: GraphTaskUnitProgressValue | None,
) -> dict[str, Any]:
    """Use the same canonical progress and compound ownership for every task."""
    clarification_count = sum(
        1
        for action in pending_actions
        if action.get("action_type") == "clarification"
        and action.get("step_id") == step_id
        and action.get("task_id") == task_id
    )
    exhausted = any(
        action.get("action_type") == "task_unit_exhausted"
        and action.get("step_id") == step_id
        and action.get("task_id") == task_id
        for action in pending_actions
    )
    fields = {
        "task_region_id": region_id,
        "graph_state": state,
        "status": "failed"
        if progress and progress.disposition == "retry_exhausted"
        else _task_status(state),
        "current_attempt": progress.attempt_number if progress else 0,
        "graph_progress_available": progress is not None,
        "graph_disposition": progress.disposition if progress else None,
        "attempts_summary": [
            AttemptOutcome(attempt_num=a.attempt_num, outcome=a.outcome) for a in progress.attempts
        ]
        if progress
        else [],
        "graph_blockers": list(progress.blockers) if progress else [],
        "graph_node_states": progress.node_states if progress else {},
        "available_actions": available_actions or [],
        "max_attempts": progress.max_attempts
        if progress and progress.max_attempts is not None
        else fallback_max_attempts,
        "pending_clarification_count": clarification_count,
        "pending_action_type": (
            "clarification" if clarification_count else "task_unit_exhausted" if exhausted else None
        ),
    }
    if unit is not None:
        fields.update(_task_unit_fields(unit, requires_input=clarification_count > 0 or exhausted))
    return fields


def _task_unit_fields(unit: GraphTaskUnitProgressValue, *, requires_input: bool) -> dict[str, Any]:
    """A task unit's own facts replace the region's: phase and revision N of M.

    The region's task state reads `needs_revision` while a later revision
    builds, and node attempt counters restart with each revision.
    """
    status: str = unit.phase
    if unit.status == "open" and status == "pending_user_action" and not requires_input:
        # An open unit's suspended worker has a saved builder checkpoint.
        status = TaskStatus.PAUSED.value
    return {
        "status": status,
        "current_attempt": unit.revision,
        "max_attempts": unit.revision_budget,
        "graph_progress_available": True,
        "graph_disposition": (
            unit.status if unit.status != "open" else "revising" if unit.revision > 1 else None
        ),
        "attempts_summary": [
            AttemptOutcome(attempt_num=attempt.attempt_num, outcome=attempt.outcome)
            for attempt in unit.attempts
        ],
    }


def graph_step_summaries(
    routine: RoutineConfig | None,
    *,
    task_states: dict[str, str],
    node_states: dict[str, str],
    pending_actions: list[dict[str, Any]],
    run_status: str,
    task_progress: dict[str, GraphTaskProgressValue] | None = None,
    available_actions: list[str] | None = None,
    unit_progress: dict[str, GraphTaskUnitProgressValue] | None = None,
) -> list[StepSummary]:
    """Present routine structure with status sourced from graph projections."""
    task_progress = task_progress or {}
    unit_progress = unit_progress or {}
    if routine is None:
        return []
    steps: list[StepSummary] = []
    known_regions: set[str] = set()
    for step in routine.steps:
        tasks: list[TaskSummary] = []
        for task in step.tasks:
            region_id = task_region_id(step.id, task.id)
            known_regions.add(region_id)
            fields = _task_progress_fields(
                region_id,
                step.id,
                task.id,
                task_states.get(region_id),
                task_progress.get(region_id),
                pending_actions,
                available_actions,
                task.retry.max_attempts,
                unit_progress.get(region_id),
            )
            tasks.append(
                TaskSummary(
                    id=task.id,
                    step_id=step.id,
                    config_id=task.id,
                    title=task.title,
                    **fields,
                    grade_summary=[
                        GradeSummaryItem(
                            priority=requirement.priority.value,
                            grade=next(
                                (
                                    grade.grade
                                    for grade in task_progress[region_id].grades
                                    if grade.requirement_id == requirement.id
                                ),
                                None,
                            )
                            if region_id in task_progress
                            else None,
                        )
                        for requirement in task.requirements
                    ],
                )
            )
        planner_completed = step.kind == "planner" and node_states.get(
            step_graph_node_id("planner", step.id)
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
                pending_action_count=sum(
                    1 for action in pending_actions if action.get("step_id") == step.id
                ),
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
        for region_id in dynamic_regions:
            progress = task_progress.get(region_id)
            if progress is None or progress.step_id is None or progress.task_id is None:
                continue
            step_id = progress.step_id
            task_id = progress.task_id
            target = by_step.get(step_id)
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
            if target.config_id != step_id:
                target.pending_action_count = (target.pending_action_count or 0) + sum(
                    1
                    for action in pending_actions
                    if action.get("step_id") == step_id and action.get("task_id") == task_id
                )
            target.tasks.append(
                TaskSummary(
                    id=task_id,
                    step_id=step_id,
                    config_id=task_id,
                    title=progress.title if progress and progress.title else task_id,
                    **_task_progress_fields(
                        region_id,
                        step_id,
                        task_id,
                        task_states.get(region_id),
                        task_progress.get(region_id),
                        pending_actions,
                        available_actions,
                        None,
                        unit_progress.get(region_id),
                    ),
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
