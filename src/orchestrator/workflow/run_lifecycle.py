"""Command handlers for run and task entity creation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from orchestrator.config import ExecutionMode, RunStatus
from orchestrator.state import Run
from orchestrator.workflow.events import RunCreated, RunDeleted

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from orchestrator.db.access.event_store_v2 import SqliteEventStore
    from orchestrator.workflow.events.types import WorkflowEvent


class CreateRunCommand(BaseModel):
    run_id: str
    routine_id: str
    project_path: str
    repo_name: str
    pause_reason: str | None = None
    last_error: str | None = None
    execution_mode: ExecutionMode = "graph"
    config: dict[str, Any] = Field(default_factory=dict)
    parent_run_id: str | None = None
    parent_task_id: str | None = None
    routine_sha: str | None = None
    routine_source: str | None = None
    routine_embedded: dict[str, Any] | None = None
    routine_path: str | None = None
    routine_commit: str | None = None
    parent_slice_id: str | None = None
    oversight_state: dict[str, Any] = Field(default_factory=dict)
    runner_type: str | None = None
    runner_config: dict[str, Any] = Field(default_factory=dict)
    verifier_model: str | None = None
    worktree_enabled: bool = True
    worktree_path: str | None = None
    delete_worktree_on_completion: bool = False
    source_branch: str | None = None
    source_branch_sha: str | None = None
    intended_seed_sha: str | None = None
    merge_strategy: str | None = None
    env_file_specs: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    env_source_dir: str | None = None
    current_step_index: int = 0
    created_at: str | None = None
    updated_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    agent_runner_started_at: str | None = None
    total_duration_ms: int = 0
    total_num_actions: int = 0
    token_usage_by_model: list[dict[str, Any]] | None = None
    transition_tracker: dict[str, Any] | None = None


class DeleteRunCommand(BaseModel):
    run_id: str
    deleted_by: str | None = None
    reason: str | None = None


def build_create_run_command(run: Run, *, project_path: str = "") -> CreateRunCommand:
    """Translate a runtime Run into explicit event-sourced creation metadata."""
    return CreateRunCommand(
        run_id=run.id,
        routine_id=run.routine_id or "",
        project_path=project_path,
        repo_name=run.repo_name,
        pause_reason=run.pause_reason,
        last_error=run.last_error,
        execution_mode="graph",
        config=run.config,
        parent_run_id=run.parent_run_id,
        parent_task_id=run.parent_task_id,
        routine_sha=run.routine_sha,
        routine_source=run.routine_source.value if run.routine_source else None,
        routine_embedded=run.routine_embedded,
        routine_path=run.routine_path,
        routine_commit=run.routine_commit,
        parent_slice_id=run.parent_slice_id,
        oversight_state=run.oversight_state,
        runner_type=run.agent_runner_type.value if run.agent_runner_type else None,
        runner_config=run.agent_runner_config,
        verifier_model=run.verifier_model,
        worktree_enabled=run.worktree_enabled,
        worktree_path=run.worktree_path,
        delete_worktree_on_completion=run.delete_worktree_on_completion,
        source_branch=run.source_branch,
        source_branch_sha=run.source_branch_sha,
        intended_seed_sha=run.intended_seed_sha,
        merge_strategy=run.merge_strategy,
        env_file_specs=[spec.model_dump(mode="json") for spec in run.env_file_specs],
        env_source_dir=run.env_source_dir,
        current_step_index=run.current_step_index,
        created_at=run.created_at.isoformat(),
        updated_at=run.updated_at.isoformat(),
        started_at=run.started_at.isoformat() if run.started_at else None,
        completed_at=run.completed_at.isoformat() if run.completed_at else None,
        agent_runner_started_at=run.agent_runner_started_at.isoformat()
        if run.agent_runner_started_at
        else None,
        total_duration_ms=run.total_duration_ms,
        total_num_actions=run.total_num_actions,
        token_usage_by_model=[usage.model_dump(mode="json") for usage in run.token_usage_by_model]
        or None,
        transition_tracker=run.transition_tracker.model_dump(mode="json")
        if run.transition_tracker
        else None,
    )


async def handle_create_run(
    cmd: CreateRunCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunCreated(
        run_id=cmd.run_id,
        routine_id=cmd.routine_id,
        project_path=cmd.project_path,
        repo_name=cmd.repo_name,
        status=RunStatus.DRAFT,
        pause_reason=cmd.pause_reason,
        last_error=cmd.last_error,
        execution_mode=cmd.execution_mode,
        config=cmd.config,
        parent_run_id=cmd.parent_run_id,
        parent_task_id=cmd.parent_task_id,
        routine_sha=cmd.routine_sha,
        routine_source=cmd.routine_source,
        routine_embedded=cmd.routine_embedded,
        routine_path=cmd.routine_path,
        routine_commit=cmd.routine_commit,
        parent_slice_id=cmd.parent_slice_id,
        oversight_state=cmd.oversight_state,
        runner_type=cmd.runner_type,
        runner_config=cmd.runner_config,
        verifier_model=cmd.verifier_model,
        worktree_enabled=cmd.worktree_enabled,
        worktree_path=cmd.worktree_path,
        delete_worktree_on_completion=cmd.delete_worktree_on_completion,
        source_branch=cmd.source_branch,
        source_branch_sha=cmd.source_branch_sha,
        intended_seed_sha=cmd.intended_seed_sha,
        merge_strategy=cmd.merge_strategy,
        env_file_specs=cmd.env_file_specs,
        env_source_dir=cmd.env_source_dir,
        current_step_index=cmd.current_step_index,
        created_at=cmd.created_at,
        updated_at=cmd.updated_at,
        started_at=cmd.started_at,
        completed_at=cmd.completed_at,
        agent_runner_started_at=cmd.agent_runner_started_at,
        total_duration_ms=cmd.total_duration_ms,
        total_num_actions=cmd.total_num_actions,
        token_usage_by_model=cmd.token_usage_by_model,
        transition_tracker=cmd.transition_tracker,
    )

    await event_store.append([event])
    return [event]


async def handle_delete_run(
    cmd: DeleteRunCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunDeleted(
        run_id=cmd.run_id,
        deleted_by=cmd.deleted_by,
        reason=cmd.reason,
    )
    await event_store.append([event])
    return [event]
