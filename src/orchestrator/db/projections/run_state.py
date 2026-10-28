"""RunStateProjector: maintains the run read-model from events."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import json

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db.orm.models import RunModel
from orchestrator.workflow import (
    AgentChangedEvent,
    RunCreated,
    RunDeleted,
    RunMetadataUpdated,
    RunWorktreeCommitCompleted,
    RunWorktreeCommitFailed,
    RunWorktreeCommitRequested,
    RunWorktreeCreationFailed,
    RunWorktreeCreationRequested,
    RunWorktreeUpdated,
    WorkflowEvent,
)

from orchestrator.time_utils import format_utc_datetime

logger = logging.getLogger(__name__)


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return None


def _datetime_param(value: Any) -> str | None:
    parsed = _parse_datetime(value)
    return format_utc_datetime(parsed) if parsed is not None else None


def _json_dump(value: Any) -> str:
    return json.dumps(value)


class RunStateProjector:
    """Maintains the run read-model from lifecycle events."""

    handled_events: frozenset[type] = frozenset(
        {
            RunCreated,
            RunWorktreeCreationFailed,
            RunWorktreeCreationRequested,
            RunWorktreeUpdated,
            RunMetadataUpdated,
            AgentChangedEvent,
            RunDeleted,
        }
    )

    async def handle(self, event: WorkflowEvent, session: AsyncSession) -> None:
        match event:
            case RunCreated():
                await session.execute(
                    text(
                        "INSERT OR IGNORE INTO runs"
                        " (id, repo_name, status, pause_reason, last_error,"
                        " config, routine_id, parent_run_id, parent_task_id,"
                        " routine_sha, routine_source, routine_embedded,"
                        " routine_path, routine_commit, parent_slice_id,"
                        " runner_type, runner_config, verifier_model,"
                        " worktree_enabled, worktree_path, delete_worktree_on_completion,"
                        " source_branch, source_branch_sha, intended_seed_sha, merge_strategy,"
                        " oversight_state, env_file_specs, env_source_dir,"
                        " total_duration_ms, total_num_actions,"
                        " token_usage_by_model,"
                        " created_at, updated_at, started_at, completed_at, runner_started_at)"
                        " VALUES (:id, :repo_name, :status, :pause_reason, :last_error,"
                        " :config, :routine_id,"
                        " :parent_run_id, :parent_task_id,"
                        " :routine_sha, :routine_source, :routine_embedded,"
                        " :routine_path, :routine_commit, :parent_slice_id,"
                        " :runner_type, :runner_config, :verifier_model,"
                        " :worktree_enabled, :worktree_path, :delete_worktree_on_completion,"
                        " :source_branch, :source_branch_sha, :intended_seed_sha, :merge_strategy,"
                        " :oversight_state, :env_file_specs, :env_source_dir,"
                        " :total_duration_ms, :total_num_actions,"
                        " :token_usage_by_model,"
                        " :created_at, :updated_at, :started_at, :completed_at, :runner_started_at)"
                    ),
                    {
                        "id": event.run_id,
                        "repo_name": event.repo_name,
                        "status": getattr(event.status, "value", event.status),
                        "pause_reason": event.pause_reason,
                        "last_error": event.last_error,
                        "config": json.dumps(event.config),
                        "routine_id": event.routine_id or None,
                        "parent_run_id": event.parent_run_id,
                        "parent_task_id": event.parent_task_id,
                        "routine_sha": event.routine_sha,
                        "routine_source": event.routine_source,
                        "routine_embedded": _json_dump(event.routine_embedded),
                        "routine_path": event.routine_path,
                        "routine_commit": event.routine_commit,
                        "parent_slice_id": event.parent_slice_id,
                        "runner_type": event.runner_type,
                        "runner_config": _json_dump(event.runner_config),
                        "verifier_model": event.verifier_model,
                        "worktree_enabled": 1 if event.worktree_enabled else 0,
                        "worktree_path": event.worktree_path,
                        "delete_worktree_on_completion": 1
                        if event.delete_worktree_on_completion
                        else 0,
                        "source_branch": event.source_branch,
                        "source_branch_sha": event.source_branch_sha,
                        "intended_seed_sha": event.intended_seed_sha,
                        "merge_strategy": event.merge_strategy,
                        "oversight_state": _json_dump(event.oversight_state),
                        "env_file_specs": _json_dump(event.env_file_specs),
                        "env_source_dir": event.env_source_dir,
                        "total_duration_ms": event.total_duration_ms,
                        "total_num_actions": event.total_num_actions,
                        "token_usage_by_model": _json_dump(event.token_usage_by_model),
                        "created_at": _datetime_param(event.created_at)
                        or _datetime_param(event.timestamp),
                        "updated_at": _datetime_param(event.updated_at)
                        or _datetime_param(event.timestamp),
                        "started_at": _datetime_param(event.started_at),
                        "completed_at": _datetime_param(event.completed_at),
                        "runner_started_at": _datetime_param(event.agent_runner_started_at),
                    },
                )
            case RunDeleted():
                model = await session.get(RunModel, event.run_id)
                if model is not None:
                    await session.delete(model)
            case RunWorktreeUpdated():
                values: dict[str, Any] = {"worktree_path": event.worktree_path}
                if event.source_branch_sha is not None:
                    values["source_branch_sha"] = event.source_branch_sha
                await session.execute(
                    update(RunModel).where(RunModel.id == event.run_id).values(**values)
                )
            case (
                RunWorktreeCreationRequested()
                | RunWorktreeCreationFailed()
                | RunWorktreeCommitRequested()
                | RunWorktreeCommitCompleted()
                | RunWorktreeCommitFailed()
            ):
                await session.execute(
                    update(RunModel)
                    .where(RunModel.id == event.run_id)
                    .values(updated_at=event.timestamp)
                )
            case RunMetadataUpdated():
                row = await session.execute(
                    select(RunModel.runner_config).where(RunModel.id == event.run_id)
                )
                current_config = dict(row.scalar_one_or_none() or {})
                current_config.update(event.runner_config_delta)
                await session.execute(
                    update(RunModel)
                    .where(RunModel.id == event.run_id)
                    .values(runner_config=current_config, updated_at=event.timestamp)
                )
            case AgentChangedEvent():
                await session.execute(
                    update(RunModel)
                    .where(RunModel.id == event.run_id)
                    .values(
                        runner_type=event.new_agent.value,
                        runner_config=event.new_agent_runner_config,
                    )
                )
            case _:
                pass

    async def rebuild(self, events: Sequence[WorkflowEvent], session: AsyncSession) -> None:
        for event in events:
            if type(event) in self.handled_events:
                await self.handle(event, session)
