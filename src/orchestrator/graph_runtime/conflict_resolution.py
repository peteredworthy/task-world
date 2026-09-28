"""Durable conflict-resolution jobs owned by the graph runtime.

Back-merge deliberately leaves a graph run paused. Normal DAG workers cannot
run in that state, so this auxiliary job owns one runner and its worktree
effects without advancing the graph lifecycle or invoking RunWorkflow.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config.enums import AgentRunnerType, SELECTABLE_AGENT_RUNNER_TYPES
from orchestrator.db import GraphConflictResolutionJobModel, RunModel
from orchestrator.git import get_conflict_blocks, get_conflict_files
from orchestrator.graph_runtime.lifecycle_view import read_graph_lifecycle_view
from orchestrator.graph_runtime.process_ownership import (
    ExecutionCancellation,
    RunnerProcessIdentity,
    RunnerOwnedProcessRegistry,
    read_runner_process_identity,
    runner_process_identity_is_alive,
    signal_exact_runner_process,
)
from orchestrator.runners import AgentRunner, ExecutionContext, create_agent_runner

logger = logging.getLogger(__name__)


class ConflictResolutionUnavailableError(Exception):
    """The requested graph conflict job cannot safely be admitted."""


class ConflictResolutionJob(BaseModel):
    model_config = ConfigDict(frozen=True)

    job_id: str
    run_id: str
    status: str
    runner_type: AgentRunnerType
    conflict_files: tuple[str, ...]
    error: str | None


def _job_view(row: GraphConflictResolutionJobModel) -> ConflictResolutionJob:
    return ConflictResolutionJob(
        job_id=row.job_id,
        run_id=row.run_id,
        status=row.status,
        runner_type=AgentRunnerType(row.runner_type),
        conflict_files=tuple(row.conflict_files),
        error=row.error,
    )


def _create_runner(
    runner_type: AgentRunnerType, config: dict[str, Any], run_id: str
) -> AgentRunner:
    return create_agent_runner(runner_type, config, run_id=run_id, phase="building")


class GraphConflictResolutionJobs:
    """DB admission and process-owned execution for paused graph review jobs."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        runner_factory: Callable[[AgentRunnerType, dict[str, Any], str], AgentRunner] = (
            _create_runner
        ),
        process_registry: RunnerOwnedProcessRegistry | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        poll_interval_seconds: float = 1.0,
    ) -> None:
        self._session_factory = session_factory
        self._runner_factory = runner_factory
        self._process_registry = process_registry
        self._clock = clock
        self._poll_interval_seconds = poll_interval_seconds
        self._poller: asyncio.Task[None] | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def request(
        self,
        run_id: str,
        runner_type: AgentRunnerType | None,
        runner_config: dict[str, Any] | None,
    ) -> ConflictResolutionJob:
        async with self._session_factory() as session:
            run = await session.get(RunModel, run_id)
            if run is None:
                raise ConflictResolutionUnavailableError("Run not found")
            if run.execution_mode != "graph":
                raise ConflictResolutionUnavailableError(
                    "Conflict-resolution jobs require a graph run"
                )
            if (await read_graph_lifecycle_view(session, run_id)).status != "paused":
                raise ConflictResolutionUnavailableError(
                    "Conflict resolution requires a paused graph run"
                )
            if not run.worktree_path:
                raise ConflictResolutionUnavailableError("Run has no worktree")
            selected = runner_type or (
                AgentRunnerType(run.runner_type) if run.runner_type is not None else None
            )
            if selected is None or selected not in SELECTABLE_AGENT_RUNNER_TYPES:
                raise ConflictResolutionUnavailableError(
                    "Select an available agent runner for conflict resolution"
                )
            config = (
                runner_config
                if runner_type is not None and runner_config is not None
                else run.runner_config or {}
            )
            files = await get_conflict_files(Path(run.worktree_path))
            if not files:
                raise ConflictResolutionUnavailableError("No merge conflicts to resolve")
            row = GraphConflictResolutionJobModel(
                job_id=str(uuid4()),
                run_id=run_id,
                active_run_id=run_id,
                status="pending",
                runner_type=selected.value,
                runner_config=config,
                conflict_files=files,
                error=None,
                created_at=self._clock(),
            )
            session.add(row)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise ConflictResolutionUnavailableError(
                    "A conflict-resolution job is already active for this run"
                ) from exc
            return _job_view(row)

    async def get(self, run_id: str, job_id: str) -> ConflictResolutionJob | None:
        async with self._session_factory() as session:
            row = await session.get(GraphConflictResolutionJobModel, job_id)
            return _job_view(row) if row is not None and row.run_id == run_id else None

    async def latest(self, run_id: str) -> ConflictResolutionJob | None:
        async with self._session_factory() as session:
            row = await session.scalar(
                select(GraphConflictResolutionJobModel)
                .where(GraphConflictResolutionJobModel.run_id == run_id)
                .order_by(GraphConflictResolutionJobModel.created_at.desc())
                .limit(1)
            )
            return _job_view(row) if row is not None else None

    async def has_active(self, run_id: str) -> bool:
        async with self._session_factory() as session:
            return (
                await session.scalar(
                    select(GraphConflictResolutionJobModel.job_id)
                    .where(GraphConflictResolutionJobModel.active_run_id == run_id)
                    .limit(1)
                )
                is not None
            )

    async def recover_interrupted(self) -> None:
        """Never replay an unjoined pre-restart runner into a shared worktree."""
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(GraphConflictResolutionJobModel).where(
                        GraphConflictResolutionJobModel.status == "running"
                    )
                )
            ).all()
            for row in rows:
                raw_identity = row.runner_process_identity
                identity = (
                    RunnerProcessIdentity(**raw_identity)
                    if isinstance(raw_identity, dict)
                    else None
                )
                if identity is not None and runner_process_identity_is_alive(identity):
                    await asyncio.to_thread(signal_exact_runner_process, identity, force=True)
                    for _ in range(50):
                        if not runner_process_identity_is_alive(identity):
                            break
                        await asyncio.sleep(0.1)
                if identity is not None and runner_process_identity_is_alive(identity):
                    row.status = "recovery_needed"
                    row.error = "The prior runner process could not be stopped; the worktree remains reserved"
                elif identity is None and row.runner_runtime_mode == "host_process":
                    row.status = "recovery_needed"
                    row.error = "The prior runner did not report an exact process identity; the worktree remains reserved"
                else:
                    row.status = "failed"
                    row.active_run_id = None
                    row.error = "Runner ownership was lost during server restart; inspect the worktree before retrying"
                    row.finished_at = self._clock()
            await session.commit()

    async def dispatch_one(self) -> asyncio.Task[None] | None:
        """Claim one queued job and return the exact locally owned task."""
        async with self._session_factory() as session:
            job_id = await session.scalar(
                select(GraphConflictResolutionJobModel.job_id)
                .where(GraphConflictResolutionJobModel.status == "pending")
                .order_by(GraphConflictResolutionJobModel.created_at)
                .limit(1)
            )
            if job_id is None:
                return None
            result = await session.execute(
                update(GraphConflictResolutionJobModel)
                .where(
                    GraphConflictResolutionJobModel.job_id == job_id,
                    GraphConflictResolutionJobModel.status == "pending",
                )
                .values(status="running", started_at=self._clock())
                .returning(GraphConflictResolutionJobModel.job_id)
            )
            claimed = result.scalar_one_or_none()
            await session.commit()
            if claimed is None:
                return None
        task = asyncio.create_task(self._run_claimed(job_id))
        self._tasks[job_id] = task
        task.add_done_callback(lambda done: self._tasks.pop(job_id, None))
        return task

    async def _finish(self, job_id: str, *, success: bool, error: str | None) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(GraphConflictResolutionJobModel)
                .where(GraphConflictResolutionJobModel.job_id == job_id)
                .values(
                    status="completed" if success else "failed",
                    error=error,
                    active_run_id=None,
                    finished_at=self._clock(),
                )
            )
            await session.commit()

    async def _run_claimed(self, job_id: str) -> None:
        registry = self._process_registry
        cancellation = ExecutionCancellation()
        task = asyncio.current_task()
        assert task is not None
        registered = False
        runner: AgentRunner | None = None
        try:
            async with self._session_factory() as session:
                row = await session.get(GraphConflictResolutionJobModel, job_id)
                assert row is not None
                run = await session.get(RunModel, row.run_id)
                if run is None or run.worktree_path is None:
                    raise ConflictResolutionUnavailableError("Run worktree is unavailable")
                if (await read_graph_lifecycle_view(session, run.id)).status != "paused":
                    raise ConflictResolutionUnavailableError("Graph run is no longer paused")
                run_id = run.id
                worktree_path = Path(run.worktree_path)
                runner_type = AgentRunnerType(row.runner_type)
                runner_config = dict(row.runner_config)
            files = await get_conflict_files(worktree_path)
            if not files:
                await self._finish(job_id, success=True, error=None)
                return
            if registry is not None:
                registry.reserve(run_id, job_id, cancellation)
                registry.register(job_id, task, cancellation)
                registered = True
                task.add_done_callback(lambda done: registry.unregister(job_id, done))
            runner = self._runner_factory(runner_type, runner_config, run_id)
            runtime_mode = runner.info.runtime_observation.mode
            if runtime_mode == "unsupported":
                raise ConflictResolutionUnavailableError(
                    "Selected runner cannot prove process ownership for a graph conflict job"
                )
            async with self._session_factory() as session:
                await session.execute(
                    update(GraphConflictResolutionJobModel)
                    .where(GraphConflictResolutionJobModel.job_id == job_id)
                    .values(runner_runtime_mode=runtime_mode)
                )
                await session.commit()
            cancellation.runner_cancel = runner.cancel
            prompt = (
                "Resolve the in-progress Git merge conflicts in this run worktree. "
                "Preserve the intent of both sides, remove conflict markers, and stage "
                "every resolved path with git add. Do not commit or abort the merge. "
                "Finish only when git reports no unmerged paths.\n\n"
                "Conflicted paths:\n" + "\n".join(f"- {path}" for path in files)
            )
            context = ExecutionContext(
                run_id=run_id,
                execution_id=job_id,
                task_id=job_id,
                working_dir=str(worktree_path),
                prompt=prompt,
                requirements=["Resolve and stage all merge-conflicted paths"],
            )

            async def on_checklist_update(_id: str, _status: Any, _reason: str | None) -> None:
                return None

            async def on_submit(_args: Any = None) -> None:
                return None

            kwargs: dict[str, Any] = {}
            if "on_agent_metadata" in inspect.signature(runner.execute).parameters:

                async def on_agent_metadata(metadata: dict[str, Any]) -> None:
                    raw_pid = metadata.get("pid")
                    if not isinstance(raw_pid, int) or isinstance(raw_pid, bool) or raw_pid <= 0:
                        return
                    identity = read_runner_process_identity(raw_pid)
                    if identity is None:
                        return
                    async with self._session_factory() as session:
                        await session.execute(
                            update(GraphConflictResolutionJobModel)
                            .where(GraphConflictResolutionJobModel.job_id == job_id)
                            .values(
                                runner_process_identity={
                                    "pid": identity.pid,
                                    "create_time": identity.create_time,
                                    "command_sha256": identity.command_sha256,
                                }
                            )
                        )
                        await session.commit()

                kwargs["on_agent_metadata"] = on_agent_metadata
            cancellation.runner_call_active = True
            try:
                result = await runner.execute(context, on_checklist_update, on_submit, **kwargs)
            finally:
                cancellation.runner_call_active = False
            remaining = await get_conflict_files(worktree_path)
            if not result.success:
                raise ConflictResolutionUnavailableError(result.error or "Agent execution failed")
            if remaining:
                raise ConflictResolutionUnavailableError(
                    "Agent left unresolved merge conflicts: " + ", ".join(remaining)
                )
            marked = [
                path
                for path in files
                if (worktree_path / path).exists()
                and await get_conflict_blocks(worktree_path, path)
            ]
            if marked:
                raise ConflictResolutionUnavailableError(
                    "Agent staged files with conflict markers: " + ", ".join(marked)
                )
            await self._finish(job_id, success=True, error=None)
        except asyncio.CancelledError:
            if runner is not None:
                await runner.cancel()
            await self._finish(
                job_id, success=False, error="Conflict-resolution job was interrupted"
            )
            raise
        except Exception as exc:
            await self._finish(job_id, success=False, error=str(exc))
        finally:
            if registry is not None and not registered:
                registry.release_reservation(job_id, cancellation)

    async def _poll(self) -> None:
        while True:
            try:
                await self.dispatch_one()
            except Exception:
                logger.exception("graph conflict-resolution job dispatch failed")
            await asyncio.sleep(self._poll_interval_seconds)

    async def start(self) -> None:
        await self.recover_interrupted()
        self._poller = asyncio.create_task(self._poll())

    async def stop(self) -> None:
        if self._poller is not None:
            self._poller.cancel()
            await asyncio.gather(self._poller, return_exceptions=True)
            self._poller = None
        for task in tuple(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
