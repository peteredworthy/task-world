"""Shared worktree event commands for run creation, reset, and commit."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel

from orchestrator.workflow.events import (
    RunWorktreeCommitCompleted,
    RunWorktreeCommitFailed,
    RunWorktreeCommitRequested,
    RunWorktreeCreationFailed,
    RunWorktreeCreationRequested,
    RunWorktreeResetCompleted,
    RunWorktreeResetFailed,
    RunWorktreeResetRequested,
    RunWorktreeUpdated,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from orchestrator.db.access.event_store_v2 import SqliteEventStore
    from orchestrator.workflow.events.types import WorkflowEvent


class UpdateRunWorktreeCommand(BaseModel):
    run_id: str
    worktree_path: str
    source_branch_sha: str | None = None


class RequestRunWorktreeCreationCommand(BaseModel):
    run_id: str
    repo_name: str
    source_branch: str


class FailRunWorktreeCreationCommand(BaseModel):
    run_id: str
    error: str


class RequestRunWorktreeResetCommand(BaseModel):
    run_id: str
    worktree_path: str
    reset_type: str
    target_ref: str | None = None
    branch_name: str | None = None
    head_before: str | None = None
    reason: str | None = None


class CompleteRunWorktreeResetCommand(BaseModel):
    run_id: str
    worktree_path: str
    reset_type: str
    target_ref: str | None = None
    branch_name: str | None = None
    head_before: str | None = None
    head_after: str | None = None
    reason: str | None = None


class FailRunWorktreeResetCommand(BaseModel):
    run_id: str
    worktree_path: str
    reset_type: str
    error: str
    target_ref: str | None = None
    branch_name: str | None = None
    head_before: str | None = None
    reason: str | None = None


class RequestRunWorktreeCommitCommand(BaseModel):
    run_id: str
    task_id: str
    attempt_id: str | None = None
    worktree_path: str
    commit_type: str
    message: str
    reason: str | None = None
    head_before: str | None = None


class CompleteRunWorktreeCommitCommand(BaseModel):
    run_id: str
    task_id: str
    attempt_id: str | None = None
    worktree_path: str
    commit_type: str
    message: str
    created_commit: bool = False
    reason: str | None = None
    head_before: str | None = None
    head_after: str | None = None
    commit_sha: str | None = None
    accepted_tree_sha: str | None = None


class FailRunWorktreeCommitCommand(BaseModel):
    run_id: str
    task_id: str
    attempt_id: str | None = None
    worktree_path: str
    commit_type: str
    message: str
    error: str
    reason: str | None = None
    head_before: str | None = None


async def handle_request_run_worktree_creation(
    cmd: RequestRunWorktreeCreationCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeCreationRequested(
        run_id=cmd.run_id,
        repo_name=cmd.repo_name,
        source_branch=cmd.source_branch,
    )
    await event_store.append([event])
    return [event]


async def handle_fail_run_worktree_creation(
    cmd: FailRunWorktreeCreationCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeCreationFailed(
        run_id=cmd.run_id,
        error=cmd.error,
    )
    await event_store.append([event])
    return [event]


async def handle_request_run_worktree_commit(
    cmd: RequestRunWorktreeCommitCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeCommitRequested(
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        attempt_id=cmd.attempt_id,
        worktree_path=cmd.worktree_path,
        commit_type=cmd.commit_type,
        message=cmd.message,
        reason=cmd.reason,
        head_before=cmd.head_before,
    )
    await event_store.append([event])
    return [event]


async def handle_complete_run_worktree_commit(
    cmd: CompleteRunWorktreeCommitCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeCommitCompleted(
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        attempt_id=cmd.attempt_id,
        worktree_path=cmd.worktree_path,
        commit_type=cmd.commit_type,
        message=cmd.message,
        created_commit=cmd.created_commit,
        reason=cmd.reason,
        head_before=cmd.head_before,
        head_after=cmd.head_after,
        commit_sha=cmd.commit_sha,
        accepted_tree_sha=cmd.accepted_tree_sha,
    )
    await event_store.append([event])
    return [event]


async def handle_fail_run_worktree_commit(
    cmd: FailRunWorktreeCommitCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeCommitFailed(
        run_id=cmd.run_id,
        task_id=cmd.task_id,
        attempt_id=cmd.attempt_id,
        worktree_path=cmd.worktree_path,
        commit_type=cmd.commit_type,
        message=cmd.message,
        error=cmd.error,
        reason=cmd.reason,
        head_before=cmd.head_before,
    )
    await event_store.append([event])
    return [event]


async def handle_request_run_worktree_reset(
    cmd: RequestRunWorktreeResetCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeResetRequested(
        run_id=cmd.run_id,
        worktree_path=cmd.worktree_path,
        reset_type=cmd.reset_type,
        target_ref=cmd.target_ref,
        branch_name=cmd.branch_name,
        head_before=cmd.head_before,
        reason=cmd.reason,
    )
    await event_store.append([event])
    return [event]


async def handle_complete_run_worktree_reset(
    cmd: CompleteRunWorktreeResetCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeResetCompleted(
        run_id=cmd.run_id,
        worktree_path=cmd.worktree_path,
        reset_type=cmd.reset_type,
        target_ref=cmd.target_ref,
        branch_name=cmd.branch_name,
        head_before=cmd.head_before,
        head_after=cmd.head_after,
        reason=cmd.reason,
    )
    await event_store.append([event])
    return [event]


async def handle_fail_run_worktree_reset(
    cmd: FailRunWorktreeResetCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeResetFailed(
        run_id=cmd.run_id,
        worktree_path=cmd.worktree_path,
        reset_type=cmd.reset_type,
        error=cmd.error,
        target_ref=cmd.target_ref,
        branch_name=cmd.branch_name,
        head_before=cmd.head_before,
        reason=cmd.reason,
    )
    await event_store.append([event])
    return [event]


async def handle_update_run_worktree(
    cmd: UpdateRunWorktreeCommand,
    event_store: "SqliteEventStore",
    session: "AsyncSession",
) -> "list[WorkflowEvent]":
    event = RunWorktreeUpdated(
        run_id=cmd.run_id,
        worktree_path=cmd.worktree_path,
        source_branch_sha=cmd.source_branch_sha,
    )
    await event_store.append([event])
    return [event]
