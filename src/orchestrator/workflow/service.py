"""Async workflow service wiring WorkflowEngine to persistent storage."""

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config.enums import (
    AgentRunnerType,
    RunStatus,
    TaskStatus,
)
from orchestrator.config.global_config import GlobalConfig
from orchestrator.config.models import AutoVerifyConfig, RoutineConfig, StepConfig, TaskConfig
from orchestrator.artifacts import (
    ArtifactGarbageCollectionConfigurationError,
    ArtifactGarbageCollectionCoordinator,
)
from orchestrator.db import (
    RunModel,
    RunRepository,
    SqliteEventStore,
    TaskModel,
    commit_with_event_outbox,
    create_wired_event_store_v2,
)
from orchestrator.workflow import (
    CompleteRunWorktreeCommitCommand,
    CompleteRunWorktreeResetCommand,
    DeleteRunCommand,
    FailRunWorktreeCommitCommand,
    FailRunWorktreeResetCommand,
    RecordTaskRevertedCommand,
    RequestRunWorktreeCommitCommand,
    RequestRunWorktreeCreationCommand,
    RequestRunWorktreeResetCommand,
    ApplyLegacyRunAction,
    LegacyRunAction,
    UpdateLatestAttemptCommand,
    UpdateRunWorktreeCommand,
    FailRunWorktreeCreationCommand,
    handle_complete_run_worktree_commit,
    handle_create_run,
    handle_complete_run_worktree_reset,
    handle_delete_run,
    handle_fail_run_worktree_commit,
    handle_fail_run_worktree_creation,
    handle_fail_run_worktree_reset,
    handle_record_task_reverted,
    handle_request_run_worktree_commit,
    handle_request_run_worktree_creation,
    handle_request_run_worktree_reset,
    handle_legacy_run_action,
    handle_update_latest_attempt,
    handle_update_run_worktree,
)
from orchestrator.workflow.artifacts import observe_step_artifact_conditions
from orchestrator.workflow.worktree_mutations import WorktreeMutationCoordinator
from orchestrator.state.models import Run, StepState, TaskState
from orchestrator.state.session import SessionStateManager
from orchestrator.state.errors import (
    TaskNotFoundError,
)
from orchestrator.workflow.engine import Clock, WorkflowEngine, decide_actionable_task
from orchestrator.workflow.errors import (
    InvalidTransitionError,
)
from orchestrator.workflow.runner_selection import ensure_executable_agent_runner
from orchestrator.workflow.events.logger import PersistentEventEmitter
from orchestrator.workflow import (
    EventSignalTransport,
    SignalQueue,
    SignalTransport,
    WorkflowSignal,
    build_create_run_command,
)
from orchestrator.workflow import (
    AgentChangedEvent,
    AttemptUpdated,
    AutoVerifyCompleted,
    BufferingEmitter,
    RunStatusChanged,
    TaskReverted,
    TaskStatusChanged,
    WorkflowEvent,
)
from orchestrator.workflow.locks import LockManager
from orchestrator.workflow.engine.transitions import (
    RecoverToTaskContext,
    StepDecisionContext,
    decide_recover_to_task,
    decide_run_completion,
    decide_step_progression,
)
from orchestrator.workflow.legacy_policy import (
    LegacyRunContext,
    LegacyRunFacts,
    LegacyNoTaskReason,
    LegacyRuntimeObservation,
    LegacyTaskRunAction,
    decide_legacy_run,
    decide_legacy_run_request,
    decide_legacy_clarification_continuation,
    decide_legacy_runtime_observation,
    decide_legacy_task_run_admission,
    legacy_run_event_from_decision,
)
from orchestrator.workflow.commands.task_run_admission import reserve_legacy_task_run
from orchestrator.workflow.completion import handle_run_completion
from orchestrator.graph_runtime import (
    GraphEventStore,
    read_graph_lifecycle_view,
)
from orchestrator.git import (
    WorktreeCommitError,
    WorktreeResetError,
    commit_uncommitted_changes_or_raise,
    get_head_commit,
    get_head_tree,
    reset_worktree_changes,
    reset_worktree_to_ref,
    resolve_branch_sha,
)
from orchestrator.git.worktree import WorktreeManager
from orchestrator.envfiles.lifecycle import EnvFileLifecycle


@dataclass
class RecoveryResult:
    """Result of a legacy run recovery operation."""

    run_id: str
    status: str
    pause_reason: str | None = None
    current_step_index: int | None = None


class RunLifecycleReadback(BaseModel):
    """Mode-routed status returned by long-poll interaction surfaces."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    status: str
    pause_reason: str | None = None
    last_error: str | None = None
    terminal: bool
    meaningful_state: bool


def find_task_config(
    routine_config: RoutineConfig, config_id: str, step_config_id: str | None = None
) -> TaskConfig | None:
    """Find a TaskConfig by config_id within a RoutineConfig. Pure function.

    Args:
        routine_config: The routine configuration to search
        config_id: The task config ID to find (e.g., "T-02")
        step_config_id: Optional step config ID to limit search to a specific step

    Returns:
        The matching TaskConfig, or None if not found
    """
    for step in routine_config.steps:
        # If step_config_id is provided, only search within that step
        if step_config_id is not None and step.id != step_config_id:
            continue
        for task in step.tasks:
            if task.id == config_id:
                return task
    return None


def find_step_config(routine_config: RoutineConfig, step_config_id: str) -> StepConfig | None:
    """Find a StepConfig by id within a RoutineConfig. Pure function."""
    for step in routine_config.steps:
        if step.id == step_config_id:
            return step
    return None


def resolve_auto_verify_config(
    run: Run, task_config_id: str, step_config_id: str | None = None
) -> AutoVerifyConfig | None:
    """Resolve the AutoVerifyConfig for a task from the run's routine_embedded.

    Args:
        run: The run containing the routine configuration
        task_config_id: The task config ID (e.g., "T-02")
        step_config_id: Optional step config ID to limit search to a specific step

    Returns:
        The AutoVerifyConfig for the task, or None if not found or empty
    """
    if run.routine_embedded is None:
        return None
    routine_config = RoutineConfig.model_validate(run.routine_embedded)
    task_config = find_task_config(routine_config, task_config_id, step_config_id)
    if task_config is None:
        return None
    if not task_config.auto_verify.items:
        return None
    return task_config.auto_verify


def resolve_task_config(
    run: Run, task_config_id: str, step_config_id: str | None = None
) -> TaskConfig | None:
    """Resolve the TaskConfig for a task from the run's routine_embedded."""
    if run.routine_embedded is None:
        return None
    routine_config = RoutineConfig.model_validate(run.routine_embedded)
    return find_task_config(routine_config, task_config_id, step_config_id)


def resolve_step_config_id_for_task(run: Run, task_id: str) -> str | None:
    """Find the routine step config id for a runtime task id."""
    for step in run.steps:
        for task in step.tasks:
            if task.id == task_id:
                return step.config_id
    return None


def _is_graph_run(run: Run) -> bool:
    """True for runs executed by the graph kernel (vs the legacy workflow)."""
    return getattr(run, "execution_mode", "legacy") == "graph"


class _ServiceClock:
    """Clock for WorkflowService that returns UTC now."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class WorkflowService:
    """Async service that bridges WorkflowEngine (sync) with persistent storage.

    Pattern for legacy engine-backed mutations:
    1. Load Run from RunRepository into a temporary SessionStateManager
    2. Create BufferingEmitter, create WorkflowEngine(state, clock, emitter)
    3. Call engine method (sync)
    4. Persist the updated projection state
    5. event_emitter.emit_batch(buffered_events) (flushes events)
    6. session.commit() (atomic)
    """

    def __init__(
        self,
        session: AsyncSession,
        repo: RunRepository | None = None,
        event_emitter: PersistentEventEmitter | None = None,
        clock: Clock | None = None,
        lock_manager: LockManager | None = None,
        global_config: GlobalConfig | None = None,
        env_lifecycle: EnvFileLifecycle | None = None,
        signal_transport: SignalTransport | None = None,
        event_store_v2: SqliteEventStore | None = None,
        artifact_gc: ArtifactGarbageCollectionCoordinator | None = None,
        worktree_mutations: WorktreeMutationCoordinator | None = None,
        event_outbox_commit: Callable[[AsyncSession], Awaitable[None]] = commit_with_event_outbox,
    ) -> None:
        self._session = session
        self._repo = repo or RunRepository(session)
        if event_store_v2 is None:
            self._store_v2 = create_wired_event_store_v2(session)
        else:
            self._store_v2 = event_store_v2
        self._event_emitter = event_emitter or PersistentEventEmitter(self._store_v2)
        self._clock = clock or _ServiceClock()
        self._lock_manager = lock_manager
        self._global_config = global_config
        self._env_lifecycle = env_lifecycle
        self._signal_transport = signal_transport
        self._artifact_gc = artifact_gc
        self._worktree_mutations = worktree_mutations or WorktreeMutationCoordinator()
        self._event_outbox_commit = event_outbox_commit

    def _build_engine(
        self, run: Run
    ) -> tuple[WorkflowEngine, SessionStateManager, BufferingEmitter]:
        """Create an engine with a temporary in-memory state manager and buffering emitter."""
        state = SessionStateManager()
        state.add_run(run)
        buffer = BufferingEmitter()
        engine = WorkflowEngine(
            state,
            clock=self._clock,
            emitter=buffer,
            lock_manager=self._lock_manager,
            auto_complete_runs=False,
        )
        return engine, state, buffer

    def _attach_task_projection_payloads(
        self,
        state: SessionStateManager,
        run_id: str,
        events: list[WorkflowEvent],
    ) -> list[WorkflowEvent]:
        """Add read-model payloads to core task events emitted by WorkflowEngine."""
        projected_events: list[WorkflowEvent] = []
        for event in events:
            projected_events.append(event)
            if not isinstance(event, (AutoVerifyCompleted, TaskStatusChanged)) or not event.task_id:
                continue
            task = state.get_task(run_id, event.task_id)
            if isinstance(event, TaskStatusChanged):
                event.current_attempt = task.current_attempt
                event.attempt_snapshots = [
                    attempt.model_dump(mode="json") for attempt in task.attempts
                ]
                projected_events.extend(self._explicit_attempt_updates_from_snapshots(event))
            else:
                event.current_attempt = task.current_attempt
                event.checklist = [item.model_dump(mode="json") for item in task.checklist]
                event.latest_attempt_snapshot = (
                    task.attempts[-1].model_dump(mode="json") if task.attempts else None
                )
                update = self._explicit_attempt_update_from_snapshot(
                    event.run_id,
                    event.task_id,
                    event.timestamp,
                    event.latest_attempt_snapshot,
                )
                if update is not None:
                    projected_events.append(update)
        return projected_events

    def _explicit_attempt_updates_from_snapshots(
        self, event: TaskStatusChanged
    ) -> list[AttemptUpdated]:
        """Build focused attempt updates for fields otherwise buried in task snapshots."""
        updates: list[AttemptUpdated] = []
        for snapshot in event.attempt_snapshots:
            update = self._explicit_attempt_update_from_snapshot(
                event.run_id,
                event.task_id,
                event.timestamp,
                snapshot,
            )
            if update is not None:
                updates.append(update)
        return updates

    def _explicit_attempt_update_from_snapshot(
        self,
        run_id: str,
        task_id: str,
        timestamp: datetime,
        snapshot: dict[str, Any] | None,
    ) -> AttemptUpdated | None:
        """Return a focused attempt update when a snapshot has durable fields."""
        if not snapshot:
            return None
        attempt_id = snapshot.get("id")
        if not attempt_id:
            return None
        update = AttemptUpdated(
            timestamp=timestamp,
            run_id=run_id,
            task_id=task_id,
            attempt_id=attempt_id,
            verifier_comment=snapshot.get("verifier_comment"),
            grade_snapshot=snapshot.get("grade_snapshot") or None,
            agent_runner_type=snapshot.get("agent_runner_type"),
            agent_model=snapshot.get("agent_model"),
            agent_settings=snapshot.get("agent_settings") or None,
            start_commit=snapshot.get("start_commit"),
            end_commit=snapshot.get("end_commit"),
        )
        if (
            update.verifier_comment is not None
            or update.grade_snapshot is not None
            or update.agent_runner_type is not None
            or update.agent_model is not None
            or update.agent_settings is not None
            or update.start_commit is not None
            or update.end_commit is not None
        ):
            return update
        return None

    async def _persist(
        self,
        state: SessionStateManager,
        run_id: str,
        buffer: BufferingEmitter,
        *,
        commit: bool = True,
        graph_admitted: bool = False,
    ) -> Run:
        """Append buffered events, let projectors update read models, then commit."""
        events = self._attach_task_projection_payloads(state, run_id, buffer.drain())
        if events:
            # Reserve authoritative legacy rows before applying buffered facts.
            # The first event for each task supplies the expected state; later
            # events in this batch may legitimately advance the same task again.
            run_events = [event for event in events if isinstance(event, RunStatusChanged)]
            expected_run_status = (
                RunStatus(run_events[0].old_status).value
                if run_events
                else state.get_run(run_id).status.value
            )
            reserved_run = await self._session.execute(
                update(RunModel)
                .where(
                    RunModel.id == run_id,
                    RunModel.execution_mode == ("graph" if graph_admitted else "legacy"),
                    *(() if graph_admitted else (RunModel.status == expected_run_status,)),
                )
                .values(updated_at=RunModel.updated_at)
            )
            if cast(CursorResult[Any], reserved_run).rowcount != 1:
                raise InvalidTransitionError("stale run", "persist accepted events")
            expected_tasks: dict[str, TaskStatus] = {}
            for event in events:
                if isinstance(event, TaskStatusChanged) and event.task_id:
                    expected_tasks.setdefault(event.task_id, TaskStatus(event.old_status))
            for task_id, expected_status in expected_tasks.items():
                reserved_task = await self._session.execute(
                    update(TaskModel)
                    .where(TaskModel.id == task_id, TaskModel.status == expected_status.value)
                    .values(status=expected_status.value)
                )
                if cast(CursorResult[Any], reserved_task).rowcount != 1:
                    raise InvalidTransitionError("stale task", task_id)
            terminal_effect_id: str | None = None
            if any(
                isinstance(event, RunStatusChanged)
                and RunStatus(event.new_status)
                in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
                and event.terminal_effect_id is None
                for event in events
            ):
                terminal_effect_id = await self._reserve_terminal_effect_id(state.get_run(run_id))
            if terminal_effect_id is not None:
                events = [
                    event.model_copy(update={"terminal_effect_id": terminal_effect_id})
                    if isinstance(event, RunStatusChanged)
                    and RunStatus(event.new_status)
                    in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
                    and event.terminal_effect_id is None
                    else event
                    for event in events
                ]
            await self._store_v2.append(events)
            self._event_emitter.notify_persisted_batch(events)
        if commit:
            await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def save_run_with_completion_transition(self, run: Run) -> Run:
        """Persist a run after applying normal completion transitions."""
        run = await self._reserve_and_reload_legacy_run(run.id)
        old_status = run.status
        _, state, buffer = self._build_engine(run)
        await self._resolve_run_completion_transition(
            run,
            state,
            buffer,
            old_status=old_status,
        )
        try:
            result = await self._persist(state, run.id, buffer, commit=False)
            terminal_effect_id = None
            if result.status in (RunStatus.COMPLETED, RunStatus.FAILED):
                terminal_effect_id = await self._finish_legacy_run_effects(
                    result, success=result.status == RunStatus.COMPLETED
                )
            await self._commit_and_finalize_terminal_effect(result.id, terminal_effect_id)
            return result
        except BaseException:
            await self._session.rollback()
            raise

    def _sanitize_agent_runner_config(self, agent_runner_config: dict[str, Any]) -> dict[str, Any]:
        """Sanitize agent runner config by removing sensitive keys.

        Creates a copy with settings like model, temperature, max_tokens, nudge settings,
        but excludes API keys, tokens, passwords, and other secrets.

        Args:
            agent_runner_config: The agent runner configuration dict

        Returns:
            A sanitized copy of the config without sensitive keys
        """
        sensitive_keys = {"api_key", "api_token", "password", "secret", "auth_token"}
        sanitized: dict[str, Any] = {}
        for key, value in agent_runner_config.items():
            # Skip sensitive keys (check case-insensitive)
            if any(sensitive in key.lower() for sensitive in sensitive_keys):
                continue
            sanitized[key] = value
        return sanitized

    def _create_worktree_manager(self, run: Run) -> WorktreeManager | None:
        """Create a WorktreeManager for a specific run's repository.

        Args:
            run: The run to create a worktree manager for

        Returns:
            WorktreeManager instance or None if global_config is not available
        """
        if self._global_config is None:
            return None

        repos_dir = self._global_config.paths.get_repos_path()
        worktrees_dir = self._global_config.paths.get_worktrees_path()
        repo_path = repos_dir / run.repo_name

        if not repo_path.is_dir():
            return None

        return WorktreeManager(
            repo_path,
            worktrees_dir,
            server_port=self._global_config.server.port,
            worktree_base_port=self._global_config.server.worktree_base_port,
        )

    def _get_signal_queue(self) -> SignalQueue:
        """Return a SignalQueue backed by the injected transport or EventSignalTransport."""
        if self._signal_transport is not None:
            return SignalQueue(self._signal_transport)
        transport = EventSignalTransport(self._store_v2)
        return SignalQueue(transport)

    async def _accept_legacy_run_action(
        self,
        run_id: str,
        action: LegacyRunAction,
        *,
        reason: str | None = None,
        error_detail: str | None = None,
        physical_stop_complete: bool = False,
        refresh_existing: bool = False,
        terminal_effect_id: str | None = None,
    ) -> list[WorkflowEvent]:
        events = await handle_legacy_run_action(
            ApplyLegacyRunAction(
                run_id=run_id,
                action=action,
                reason=reason,
                error_detail=error_detail,
                physical_stop_complete=physical_stop_complete,
                refresh_existing=refresh_existing,
                terminal_effect_id=terminal_effect_id,
                timestamp=self._clock.now(),
            ),
            self._store_v2,
            self._session,
        )
        for event in events:
            self._event_emitter.notify_persisted(event)
        return events

    # --- Delegating to WorkflowEngine ---

    async def cancel_run(self, run_id: str, reason: str | None = None) -> Run:
        """Cancel a run (ACTIVE/PAUSED -> CANCELLED) via signal queue.

        Enqueues a CANCEL signal; the consumer applies the DB transition.
        Returns the run in its current (pre-transition) state.
        """
        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            view = await read_graph_lifecycle_view(self._session, run_id)
            if view.status == "cancelled":
                return run
            if "cancel" not in view.available_actions:
                raise InvalidTransitionError(view.status, "cancelled")
            payload = {"reason": reason} if reason else None
            await self._get_signal_queue().enqueue(run_id, WorkflowSignal.CANCEL, payload)
            await commit_with_event_outbox(self._session)
            return run
        decision = decide_legacy_run_request(self._legacy_run_facts(run), LegacyRunAction.CANCEL)
        if not decision.accepted:
            raise InvalidTransitionError(run.status.value, decision.reason or "cancel")
        if decision.no_op:
            return run
        pending_run = await self.apply_stop_run(run_id) if run.status == RunStatus.ACTIVE else run
        queue = self._get_signal_queue()
        payload: dict[str, Any] | None = {"reason": reason} if reason else None
        await queue.enqueue(run_id, WorkflowSignal.CANCEL, payload)
        await commit_with_event_outbox(self._session)
        return pending_run

    async def apply_cancel_run(self, run_id: str, reason: str | None = None) -> Run:
        """Cancel a run (ACTIVE/PAUSED -> CANCELLED) via event append and projection.

        Called by the signal consumer and internal executor code.
        Handles worktree cleanup if the run has a worktree configured.
        """
        return await self._apply_terminal_stop(run_id, LegacyRunAction.CANCEL, reason)

    async def apply_fail_run(self, run_id: str, reason: str | None = None) -> Run:
        """Fail a run (ACTIVE/PAUSED -> FAILED) via event append and projection.

        This legacy transition represents failed workflow work. Graph failure
        is owned by the graph lifecycle stream.
        """
        return await self._apply_terminal_stop(run_id, LegacyRunAction.FAIL, reason)

    async def _apply_terminal_stop(
        self, run_id: str, action: LegacyRunAction, reason: str | None
    ) -> Run:
        if action not in {LegacyRunAction.CANCEL, LegacyRunAction.FAIL}:
            raise InvalidTransitionError("terminal action", action.value)
        new_status = RunStatus.CANCELLED if action == LegacyRunAction.CANCEL else RunStatus.FAILED
        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            raise InvalidTransitionError("graph lifecycle", new_status.value)
        application = decide_legacy_run(
            self._legacy_run_facts(run),
            action,
            LegacyRunContext(now=self._clock.now(), reason=reason, physical_stop_complete=True),
        )
        if not application.accepted:
            raise InvalidTransitionError(run.status.value, application.reason or action.value)
        if application.no_op:
            if application.cleanup_terminal_effect:
                await self._finalize_committed_terminal_effect(run)
            return run

        await self._pause_or_cancel_run_for_parent_control(
            run,
            action="cancel",
            reason=reason or "cancel",
        )

        try:
            terminal_effect_id = await self._reserve_terminal_effect_id(run)
            events = await self._accept_legacy_run_action(
                run_id,
                action,
                reason=reason,
                physical_stop_complete=True,
                terminal_effect_id=terminal_effect_id,
            )
            result = await self._repo.get(run_id)
            if not events:
                if result.status != run.status:
                    raise InvalidTransitionError("stale run", action.value)
                await self._finalize_committed_terminal_effect(result)
                return result
            terminal_effect_id = await self._finish_legacy_run_effects(result, success=False)
            await self._commit_and_finalize_terminal_effect(result.id, terminal_effect_id)
            return result
        except BaseException:
            await self._session.rollback()
            raise

    async def _finish_legacy_run_effects(self, run: Run, *, success: bool) -> str:
        """Complete physical effects while the accepted transition holds its row lock."""
        terminal_effect_id: str | None = None
        for stored in reversed(await self._store_v2.get_stream(run.id)):
            if stored.event_type != "run_status_changed":
                continue
            payload = json.loads(stored.payload)
            if payload.get("new_status") != run.status.value:
                continue
            terminal_effect_id = payload.get("terminal_effect_id")
            break
        if terminal_effect_id is None:
            raise InvalidTransitionError(run.status.value, "missing terminal effect identity")
        if self._env_lifecycle is not None and run.worktree_path and run.env_file_specs:
            await self._env_lifecycle.on_run_end(
                run_id=run.id,
                repo_name=run.repo_name,
                worktree_path=Path(run.worktree_path),
                success=success,
                require_manifest=True,
                terminal_effect_id=terminal_effect_id,
            )
        worktree_manager = self._create_worktree_manager(run)
        if worktree_manager is not None:
            await asyncio.to_thread(handle_run_completion, run, worktree_manager)
        return terminal_effect_id

    async def _commit_and_finalize_terminal_effect(
        self,
        run_id: str,
        terminal_effect_id: str | None,
    ) -> None:
        """Commit accepted facts before clearing durable filesystem intent."""
        await self._event_outbox_commit(self._session)
        if terminal_effect_id is not None and self._env_lifecycle is not None:
            run = await self._repo.get(run_id)
            if run.worktree_path and run.env_file_specs:
                self._env_lifecycle.finalize_terminal_effect(run_id, terminal_effect_id)

    async def _finalize_committed_terminal_effect(self, run: Run) -> None:
        """Retry only post-commit reservation cleanup for a terminal no-op."""
        if self._env_lifecycle is None or not run.worktree_path or not run.env_file_specs:
            return
        terminal_effect_id = await self._terminal_effect_id(run)
        self._env_lifecycle.finalize_terminal_effect(run.id, terminal_effect_id)

    async def _terminal_effect_id(self, run: Run) -> str:
        """Return the accepted terminal operation identity for ``run``."""
        terminal_effect_id: str | None = None
        for stored in reversed(await self._store_v2.get_stream(run.id)):
            if stored.event_type != "run_status_changed":
                continue
            payload = json.loads(stored.payload)
            if payload.get("new_status") != run.status.value:
                continue
            terminal_effect_id = payload.get("terminal_effect_id")
            break
        if terminal_effect_id is None:
            raise InvalidTransitionError(run.status.value, "missing terminal effect identity")
        return terminal_effect_id

    async def _reserve_terminal_effect_id(self, run: Run) -> str | None:
        if self._env_lifecycle is None or not run.worktree_path or not run.env_file_specs:
            return None
        committed_effect_ids: set[str] = set()
        episode_key = "initial"
        for stored in await self._store_v2.get_stream(run.id):
            if stored.event_type == "task_reverted":
                episode_key = f"recovery:{stored.position}"
            if stored.event_type != "run_status_changed":
                continue
            terminal_effect_id = json.loads(stored.payload).get("terminal_effect_id")
            if isinstance(terminal_effect_id, str):
                committed_effect_ids.add(terminal_effect_id)
        return self._env_lifecycle.reserve_terminal_effect_id(
            run.id,
            committed_effect_ids,
            episode_key,
        )

    async def start_run(self, run_id: str) -> Run:
        """Start a run (DRAFT -> ACTIVE) via signal queue.

        Enqueues a RUN_START signal; the consumer applies the DB transition.
        Returns the run in its current (pre-transition) state.
        """
        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            view = await read_graph_lifecycle_view(self._session, run_id)
            if "start" not in view.available_actions:
                raise InvalidTransitionError(view.status, "start")
            ensure_executable_agent_runner(run.agent_runner_type)
            await self._get_signal_queue().enqueue(run_id, WorkflowSignal.RUN_START)
            await commit_with_event_outbox(self._session)
            return run
        ensure_executable_agent_runner(run.agent_runner_type)
        decision = decide_legacy_run_request(self._legacy_run_facts(run), LegacyRunAction.START)
        if not decision.accepted or decision.no_op:
            raise InvalidTransitionError(run.status.value, decision.reason or "start")
        queue = self._get_signal_queue()
        await queue.enqueue(run_id, WorkflowSignal.RUN_START)
        await commit_with_event_outbox(self._session)
        return run

    async def apply_start_run(self, run_id: str) -> Run:
        """Start a run (DRAFT -> ACTIVE) via event append and projection.

        Called by the signal consumer and internal executor code.
        """
        import logging

        logger = logging.getLogger(__name__)

        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            raise InvalidTransitionError("graph lifecycle", RunStatus.ACTIVE.value)
        logger.info(
            f"Starting run {run_id}: agent_runner_type={run.agent_runner_type}, "
            f"repo={run.repo_name}, routine={run.routine_id}"
        )

        try:
            await self._accept_legacy_run_action(run_id, LegacyRunAction.START)
            result = await self._apply_initial_step_progression(run_id)
            if self._env_lifecycle is not None and result.worktree_path and result.env_file_specs:
                await self._env_lifecycle.on_run_start(
                    run_id=run_id,
                    repo_name=result.repo_name,
                    worktree_path=Path(result.worktree_path),
                    env_specs=result.env_file_specs,
                    source_dir=Path(result.env_source_dir) if result.env_source_dir else None,
                )
            await commit_with_event_outbox(self._session)
            return result
        except BaseException:
            await self._session.rollback()
            raise

    async def _apply_initial_step_progression(self, run_id: str) -> Run:
        """Persist initial condition/repeat facts under the target's run reservation."""
        run = await self._reserve_and_reload_legacy_run(run_id)
        if run.routine_embedded is None:
            return run
        _, state, buffer = self._build_engine(run)
        progression = decide_step_progression(
            run,
            RoutineConfig.model_validate(run.routine_embedded),
            StepDecisionContext(
                now=self._clock.now(),
                identity_seed=f"{run_id}:initial-progression",
                run_config=run.config,
                artifact_conditions=await observe_step_artifact_conditions(run.worktree_path),
            ),
        )
        current = progression.run
        for event in progression.events:
            buffer.emit(event)
        if progression.run_action is not None:
            current = self._buffer_legacy_run_decision(
                current,
                buffer,
                progression.run_action,
                reason=progression.run_reason,
                error_detail=progression.run_error,
                physical_stop_complete=True,
            )
        state.update_run(current)
        return await self._persist(state, run_id, buffer, commit=False)

    async def apply_stop_run(self, run_id: str) -> Run:
        """Transition a run from ACTIVE to STOPPING via the event stream.

        Called from pause_run() to make the stop observable before the
        PAUSE signal is processed by the consumer.
        """
        await self._accept_legacy_run_action(run_id, LegacyRunAction.STOP)
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def apply_complete_run(self, run_id: str) -> Run:
        """Complete a run (ACTIVE -> COMPLETED) via event append and projection."""
        try:
            run = await self._repo.get(run_id)
            application = decide_legacy_run(
                self._legacy_run_facts(run),
                LegacyRunAction.COMPLETE,
                LegacyRunContext(now=self._clock.now()),
            )
            if not application.accepted:
                raise InvalidTransitionError(
                    run.status.value,
                    application.reason or LegacyRunAction.COMPLETE.value,
                )
            if application.no_op:
                if application.cleanup_terminal_effect:
                    await self._finalize_committed_terminal_effect(run)
                return run
            terminal_effect_id = await self._reserve_terminal_effect_id(run)
            events = await self._accept_legacy_run_action(
                run_id,
                LegacyRunAction.COMPLETE,
                terminal_effect_id=terminal_effect_id,
            )
            result = await self._repo.get(run_id)
            if not events:
                await self._finalize_committed_terminal_effect(result)
                return result
            terminal_effect_id = await self._finish_legacy_run_effects(result, success=True)
            await self._commit_and_finalize_terminal_effect(result.id, terminal_effect_id)
            return result
        except BaseException:
            await self._session.rollback()
            raise

    async def apply_manual_skip_continuation(self, result: Any) -> Run:
        """Apply only the typed effect established by accepted manual progression."""
        continuation = result.continuation
        for event in result.events:
            self._event_emitter.notify_persisted(event)
        if continuation.disposition == "terminal_resolution":
            if continuation.terminal_action == LegacyRunAction.COMPLETE:
                return await self.apply_complete_run(continuation.identity.run_id)
            if continuation.terminal_action == LegacyRunAction.FAIL:
                return await self.apply_fail_run(
                    continuation.identity.run_id,
                    reason="manual_skip_progression_failed",
                )
            raise InvalidTransitionError("manual skip", "missing terminal resolution")
        if continuation.disposition == "physical_rearm":
            identity = continuation.identity
            await self._get_signal_queue().enqueue(
                identity.run_id,
                WorkflowSignal.RESUME,
                {
                    "source": "manual_skip",
                    "skipped_step_id": identity.skipped_step_id,
                    "skipped_step_index": identity.skipped_step_index,
                    "accepted_progression_id": identity.accepted_progression_id,
                    "expected_current_step_index": identity.expected_current_step_index,
                },
            )
        await commit_with_event_outbox(self._session)
        return await self._repo.get(continuation.identity.run_id)

    async def _pause_or_cancel_run_for_parent_control(
        self,
        parent: Run,
        *,
        action: Literal["pause", "cancel"],
        reason: str,
        error_detail: str | None = None,
    ) -> None:
        """Legacy parent/child run control is retired."""
        _ = (parent, action, reason, error_detail)

    async def pause_run(
        self,
        run_id: str,
        reason: str = "manual_pause",
        error_detail: str | None = None,
    ) -> Run:
        """Pause a run (ACTIVE -> STOPPING -> PAUSED) via signal queue.

        Immediately transitions ACTIVE → STOPPING so the stop is observable,
        then enqueues a PAUSE signal for the consumer to apply STOPPING → PAUSED.
        Returns the run in STOPPING state.
        Raises InvalidTransitionError if the run is not ACTIVE.
        """
        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            view = await read_graph_lifecycle_view(self._session, run_id)
            if "pause" not in view.available_actions:
                raise InvalidTransitionError(view.status, "paused")
            payload: dict[str, Any] = {"reason": reason}
            if error_detail:
                payload["error_detail"] = error_detail
            await self._get_signal_queue().enqueue(run_id, WorkflowSignal.PAUSE, payload)
            await commit_with_event_outbox(self._session)
            return run
        decision = decide_legacy_run_request(self._legacy_run_facts(run), LegacyRunAction.PAUSE)
        if not decision.accepted or decision.no_op:
            raise InvalidTransitionError(run.status.value, decision.reason or "pause")
        # Immediately visible: ACTIVE → STOPPING
        stopping_run = await self.apply_stop_run(run_id)
        queue = self._get_signal_queue()
        payload: dict[str, Any] = {"reason": reason}
        if error_detail:
            payload["error_detail"] = error_detail
        await queue.enqueue(run_id, WorkflowSignal.PAUSE, payload)
        await commit_with_event_outbox(self._session)
        return stopping_run

    async def _pause_child_run(
        self,
        child: Run,
        reason: str,
        error_detail: str | None = None,
    ) -> None:
        """Pause a single child run via event append and projection.

        Also enqueues a PAUSE signal on the child's queue so the child's
        RunWorkflow can observe the cascade and exit its execution loop on
        the next iteration. Without the signal the child's loop only
        notices the cascade when it next reads run state from the DB,
        which can be a long time if it is mid-subprocess (e.g. waiting on
        an LLM turn) — a window during which the child's nudger may kill
        the subprocess for spurious "stuck" reasons.
        """
        if child.status not in (RunStatus.ACTIVE, RunStatus.STOPPING):
            raise InvalidTransitionError(child.status.value, RunStatus.PAUSED.value)

        now = self._clock.now()
        if child.status == RunStatus.ACTIVE:
            await self._accept_legacy_run_action(child.id, LegacyRunAction.STOP)

        await self._accept_legacy_run_action(
            child.id,
            LegacyRunAction.PAUSE,
            reason=reason,
            error_detail=error_detail,
            physical_stop_complete=True,
        )

        for step in child.steps:
            for task in step.tasks:
                if task.parent_task_id is not None:
                    continue
                if task.status not in (TaskStatus.BUILDING, TaskStatus.VERIFYING):
                    continue
                latest_attempt = max(
                    task.attempts,
                    key=lambda attempt: attempt.attempt_num,
                    default=None,
                )
                if latest_attempt is None or latest_attempt.completed_at is not None:
                    continue
                await handle_update_latest_attempt(
                    UpdateLatestAttemptCommand(
                        run_id=child.id,
                        task_id=task.id,
                        attempt_id=latest_attempt.id,
                        outcome="paused",
                        paused_at=now.isoformat(),
                    ),
                    self._store_v2,
                    self._session,
                )

        await commit_with_event_outbox(self._session)

        # Best-effort PAUSE signal so the child's loop exits cleanly between
        # iterations. Failures here are non-fatal — the DB state change above
        # is the source of truth.
        import logging as _logging

        _cascade_logger = _logging.getLogger(__name__)
        try:
            queue = self._get_signal_queue()
            await queue.enqueue(
                child.id,
                WorkflowSignal.PAUSE,
                {"reason": reason, "cascade_from_parent": True},
            )
        except Exception:
            _cascade_logger.debug(
                f"Run {child.id}: failed to enqueue cascade PAUSE signal "
                "(child DB state already paused)"
            )

    async def _cancel_child_run(self, child: Run, reason: str) -> None:
        """Cancel a single child run via event append and projection."""
        if child.status not in (RunStatus.ACTIVE, RunStatus.PAUSED, RunStatus.STOPPING):
            raise InvalidTransitionError(child.status.value, RunStatus.CANCELLED.value)
        await self._accept_legacy_run_action(
            child.id, LegacyRunAction.CANCEL, reason=reason, physical_stop_complete=True
        )
        await commit_with_event_outbox(self._session)

    async def apply_pause_run(
        self,
        run_id: str,
        reason: str = "manual_pause",
        error_detail: str | None = None,
        *,
        refresh_existing: bool = True,
    ) -> Run:
        """Pause a run (ACTIVE/STOPPING -> PAUSED) via event append and projection.

        Called by the signal consumer and internal executor code.
        """
        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            raise InvalidTransitionError("graph lifecycle", RunStatus.PAUSED.value)

        await self._pause_or_cancel_run_for_parent_control(
            run,
            action="pause",
            reason=reason,
            error_detail=error_detail,
        )

        now = self._clock.now()
        events = await self._accept_legacy_run_action(
            run_id,
            LegacyRunAction.PAUSE,
            reason=reason,
            error_detail=error_detail,
            physical_stop_complete=True,
            refresh_existing=refresh_existing,
        )
        if not events or run.status == RunStatus.PAUSED:
            await commit_with_event_outbox(self._session)
            return await self._repo.get(run_id)

        for step in run.steps:
            for task in step.tasks:
                if task.parent_task_id is not None:
                    continue
                if task.status not in (TaskStatus.BUILDING, TaskStatus.VERIFYING):
                    continue
                latest_attempt = max(
                    task.attempts,
                    key=lambda attempt: attempt.attempt_num,
                    default=None,
                )
                if latest_attempt is None or latest_attempt.completed_at is not None:
                    continue
                await handle_update_latest_attempt(
                    UpdateLatestAttemptCommand(
                        run_id=run_id,
                        task_id=task.id,
                        attempt_id=latest_attempt.id,
                        outcome="paused",
                        paused_at=now.isoformat(),
                    ),
                    self._store_v2,
                    self._session,
                )

        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def apply_runtime_observation(
        self,
        run_id: str,
        observation: LegacyRuntimeObservation,
    ) -> Run:
        """Reserve, reload, and apply one runtime-owned lifecycle consequence."""
        run = await self._reserve_and_reload_legacy_run(run_id)
        decision = decide_legacy_runtime_observation(run, observation)
        if decision.no_op:
            await commit_with_event_outbox(self._session)
            return run
        if decision.action != LegacyRunAction.PAUSE:
            raise InvalidTransitionError(run.status.value, decision.action.value)
        return await self.apply_pause_run(run_id, reason=decision.reason or "unknown")

    async def apply_no_task_observation(
        self,
        run_id: str,
        observation: LegacyNoTaskReason,
    ) -> bool:
        """Revalidate scheduler evidence under the writer before applying it.

        Returns true when the executor should stop after the accepted
        consequence, or false when newer facts made a task actionable.
        """
        run = await self._reserve_and_reload_legacy_run(run_id)
        lifecycle = decide_legacy_runtime_observation(run, observation)
        if lifecycle.no_op:
            await commit_with_event_outbox(self._session)
            return True
        selection = decide_actionable_task(run)
        if selection.accepted:
            await commit_with_event_outbox(self._session)
            return False
        if selection.reason is None or selection.reason == "task_not_actionable":
            raise InvalidTransitionError("scheduler evidence", observation.value)
        fresh_observation = LegacyNoTaskReason(selection.reason)
        decision = decide_legacy_runtime_observation(run, fresh_observation)
        if decision.action == LegacyRunAction.PAUSE:
            await self.apply_pause_run(run_id, reason=decision.reason or "unknown")
        elif decision.action in {LegacyRunAction.COMPLETE, LegacyRunAction.FAIL}:
            await self.save_run_with_completion_transition(run)
        else:
            raise InvalidTransitionError(run.status.value, decision.action.value)
        return True

    async def resume_run(
        self,
        run_id: str,
        agent_runner_type: AgentRunnerType | None = None,
        agent_runner_config: dict[str, object] | None = None,
        resume_strategy: str | None = None,
        operator_request_id: str | None = None,
        expected_pause_reason: str | None = None,
        expected_last_error: str | None = None,
    ) -> Run:
        """Resume a run (PAUSED -> ACTIVE) via signal queue.

        Enqueues a RESUME signal; the consumer applies the DB transition.
        Returns the run in its current (pre-transition) state.
        Raises InvalidTransitionError if the run is not in a resumable state.

        A failed graph may be reopened only by an identified operator request.
        The consumer applies that request to the graph kernel.
        """
        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            view = await read_graph_lifecycle_view(self._session, run_id)
            if resume_strategy not in {None, "continue"}:
                raise InvalidTransitionError(
                    view.status, "graph resume supports only continue strategy"
                )
            if "resume" not in view.available_actions:
                raise InvalidTransitionError(view.status, "resume")
            if view.run_state == "failed" and not operator_request_id:
                raise InvalidTransitionError(
                    view.status, "operator resume requires request identity"
                )
            ensure_executable_agent_runner(run.agent_runner_type, agent_runner_type)
            payload: dict[str, Any] = {}
            if agent_runner_type is not None:
                payload["agent_runner_type"] = agent_runner_type.value
            if agent_runner_config is not None:
                payload["agent_runner_config"] = agent_runner_config
            if resume_strategy is not None:
                payload["resume_strategy"] = resume_strategy
            if operator_request_id is not None:
                payload["operator_request_id"] = operator_request_id
            await self._get_signal_queue().enqueue(run_id, WorkflowSignal.RESUME, payload or None)
            await commit_with_event_outbox(self._session)
            return run
        run = await self._reserve_and_reload_legacy_run(run_id)
        ensure_executable_agent_runner(run.agent_runner_type, agent_runner_type)
        if expected_pause_reason is not None and (
            run.pause_reason != expected_pause_reason or run.last_error != expected_last_error
        ):
            return run
        facts = self._legacy_run_facts(run).model_copy(
            update={"executable_runner": True} if agent_runner_type is not None else {}
        )
        decision = decide_legacy_run_request(facts, LegacyRunAction.RESUME)
        if not decision.accepted or decision.no_op:
            raise InvalidTransitionError(run.status.value, decision.reason or "resume")
        queue = self._get_signal_queue()
        payload: dict[str, Any] = {}
        if agent_runner_type is not None:
            payload["agent_runner_type"] = agent_runner_type.value
        if agent_runner_config is not None:
            payload["agent_runner_config"] = agent_runner_config
        if resume_strategy is not None:
            payload["resume_strategy"] = resume_strategy
        if expected_pause_reason is not None:
            payload["expected_pause_reason"] = expected_pause_reason
            payload["expected_last_error"] = expected_last_error
        payload["expected_pause_position"] = await self._latest_legacy_status_position(run_id)
        await queue.enqueue(run_id, WorkflowSignal.RESUME, payload or None)
        await commit_with_event_outbox(self._session)
        return run

    async def apply_graph_runner_selection(
        self,
        run_id: str,
        *,
        agent_runner_type: AgentRunnerType | None,
        agent_runner_config: dict[str, object] | None,
    ) -> Run:
        """Persist graph runner metadata without applying a workflow lifecycle transition.

        The signal consumer calls this before graph resume acceptance or driver
        arming. Replayed signals compare against the projected metadata, making
        duplicate delivery harmless.
        """
        run = await self._repo.get(run_id)
        if not _is_graph_run(run):
            raise InvalidTransitionError("legacy lifecycle", "graph runner selection")
        ensure_executable_agent_runner(run.agent_runner_type, agent_runner_type)
        old_type = run.agent_runner_type
        old_config = run.agent_runner_config or {}
        new_type = agent_runner_type if agent_runner_type is not None else old_type
        new_config = (
            agent_runner_config
            if agent_runner_config is not None
            else {}
            if old_type == AgentRunnerType.RETIRED
            else old_config
        )
        if new_type is not None and (new_type != old_type or new_config != old_config):
            event = AgentChangedEvent(
                timestamp=self._clock.now(),
                run_id=run_id,
                old_agent=old_type or AgentRunnerType.CLI_SUBPROCESS,
                new_agent=new_type,
                old_agent_runner_config=old_config,
                new_agent_runner_config=new_config,
                reason="user_changed_on_graph_resume",
            )
            await self._store_v2.append([event])
            self._event_emitter.notify_persisted(event)
            await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def apply_resume_run(
        self,
        run_id: str,
        agent_runner_type: AgentRunnerType | None = None,
        agent_runner_config: dict[str, object] | None = None,
        resume_strategy: str | None = None,
        expected_pause_reason: str | None = None,
        expected_last_error: str | None = None,
        expected_pause_position: int | None = None,
        resume_signal_position: int | None = None,
        clarification_continuation: bool = False,
    ) -> Run:
        """Resume a run (PAUSED -> ACTIVE).

        Called by the signal consumer and internal executor code.

        Args:
            run_id: The run ID
            agent_runner_type: Optional new agent runner type to use
            agent_runner_config: Optional new agent runner config to use
            resume_strategy: "continue" (default) or "revert" to reset current phase

        Returns:
            The updated run
        """
        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            raise InvalidTransitionError("graph lifecycle", RunStatus.ACTIVE.value)
        run = await self._reserve_and_reload_legacy_run(run_id)
        current_pause_position = await self._latest_legacy_status_position(run_id)
        if expected_pause_position is not None and (
            current_pause_position != expected_pause_position
        ):
            return run
        if (
            resume_signal_position is not None
            and current_pause_position is not None
            and current_pause_position > resume_signal_position
        ):
            return run
        if (
            clarification_continuation
            and not decide_legacy_clarification_continuation(self._legacy_run_facts(run)).accepted
        ):
            return run
        ensure_executable_agent_runner(run.agent_runner_type, agent_runner_type)
        if expected_pause_reason is not None and (
            run.pause_reason != expected_pause_reason or run.last_error != expected_last_error
        ):
            return run
        resume_facts = self._legacy_run_facts(run).model_copy(
            update={"executable_runner": True} if agent_runner_type is not None else {}
        )
        resume_decision = decide_legacy_run_request(resume_facts, LegacyRunAction.RESUME)
        if not resume_decision.accepted or resume_decision.no_op:
            raise InvalidTransitionError(
                run.status.value,
                resume_decision.reason or RunStatus.ACTIVE.value,
            )

        # The physical reset commits while awaiting Git I/O; fence its logical
        # consequence with exact task evidence and a new writer reservation.
        if resume_strategy == "revert":
            revert_run_evidence = (run.status, run.pause_reason, run.last_error)
            revert_status_position = await self._latest_legacy_status_position(run_id)
            revert_evidence = tuple(
                (
                    task.id,
                    task.status,
                    task.current_attempt,
                    task.attempts[-1].id if task.attempts else None,
                )
                for step in run.steps
                for task in step.tasks
                if task.status in (TaskStatus.BUILDING, TaskStatus.VERIFYING)
            )
            for step in run.steps:
                for task in step.tasks:
                    if task.status in (TaskStatus.BUILDING, TaskStatus.VERIFYING):
                        if (
                            task.status == TaskStatus.BUILDING
                            and task.attempts
                            and task.attempts[-1].start_commit
                            and run.worktree_path
                        ):
                            await self._run_event_sourced_worktree_reset(
                                run_id=run_id,
                                worktree_path=run.worktree_path,
                                reset_type="checkout_ref",
                                target_ref=task.attempts[-1].start_commit,
                                branch_name=f"orchestrator/run-{run.id}",
                                reason="resume_revert_phase_start",
                            )
                        fresh = await self._reserve_and_reload_legacy_run(run_id)
                        fresh_evidence = tuple(
                            (
                                candidate.id,
                                candidate.status,
                                candidate.current_attempt,
                                candidate.attempts[-1].id if candidate.attempts else None,
                            )
                            for candidate_step in fresh.steps
                            for candidate in candidate_step.tasks
                            if candidate.status in (TaskStatus.BUILDING, TaskStatus.VERIFYING)
                        )
                        if (
                            fresh_evidence != revert_evidence
                            or (fresh.status, fresh.pause_reason, fresh.last_error)
                            != revert_run_evidence
                            or await self._latest_legacy_status_position(run_id)
                            != revert_status_position
                        ):
                            await commit_with_event_outbox(self._session)
                            return fresh
                        run = fresh
                        reverted_at = self._clock.now()
                        events = await handle_record_task_reverted(
                            RecordTaskRevertedCommand(
                                run_id=run_id,
                                task_id=task.id,
                                new_attempt_id=str(uuid4()),
                                reverted_at=reverted_at,
                                agent_settings=self._sanitize_agent_runner_config(
                                    run.agent_runner_config
                                ),
                            ),
                            self._store_v2,
                            self._session,
                        )
                        self._event_emitter.notify_persisted(events[0])
                        break  # Only revert the first active task
                else:
                    continue
                break

            if agent_runner_type is not None or agent_runner_config is not None:
                old_agent = run.agent_runner_type
                old_config = run.agent_runner_config or {}

                # Determine new agent runner type: use provided type or keep existing
                new_agent = agent_runner_type if agent_runner_type is not None else old_agent
                new_config = (
                    agent_runner_config
                    if agent_runner_config is not None
                    else {}
                    if old_agent == AgentRunnerType.RETIRED
                    else old_config
                )

                if (old_agent != new_agent or old_config != new_config) and new_agent is not None:
                    event = AgentChangedEvent(
                        timestamp=self._clock.now(),
                        run_id=run_id,
                        event_type="agent_changed",
                        old_agent=old_agent or AgentRunnerType.CLI_SUBPROCESS,
                        new_agent=new_agent,
                        old_agent_runner_config=old_config,
                        new_agent_runner_config=new_config,
                        reason="user_changed_on_resume",
                    )
                    await self._store_v2.append([event])
                    self._event_emitter.notify_persisted(event)

            await self._accept_legacy_run_action(run_id, LegacyRunAction.RESUME)
            await commit_with_event_outbox(self._session)
            return await self._repo.get(run_id)

        # For continue strategy: clear paused_at/outcome on paused attempts so they
        # can continue where they left off.
        # Skip fan-out children — they are managed by the executor directly.
        for step in run.steps:
            for task in step.tasks:
                if task.parent_task_id is not None:
                    continue
                if task.status not in (TaskStatus.BUILDING, TaskStatus.VERIFYING):
                    continue
                latest_attempt = max(
                    task.attempts,
                    key=lambda attempt: attempt.attempt_num,
                    default=None,
                )
                if latest_attempt is None or latest_attempt.outcome != "paused":
                    continue
                await handle_update_latest_attempt(
                    UpdateLatestAttemptCommand(
                        run_id=run_id,
                        task_id=task.id,
                        attempt_id=latest_attempt.id,
                        clear_paused_state=True,
                    ),
                    self._store_v2,
                    self._session,
                )

        if agent_runner_type is not None or agent_runner_config is not None:
            old_agent = run.agent_runner_type
            old_config = run.agent_runner_config or {}

            # Determine new agent runner type: use provided type or keep existing
            new_agent = agent_runner_type if agent_runner_type is not None else old_agent
            new_config = (
                agent_runner_config
                if agent_runner_config is not None
                else {}
                if old_agent == AgentRunnerType.RETIRED
                else old_config
            )

            if (old_agent != new_agent or old_config != new_config) and new_agent is not None:
                event = AgentChangedEvent(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    event_type="agent_changed",
                    old_agent=old_agent or AgentRunnerType.CLI_SUBPROCESS,
                    new_agent=new_agent,
                    old_agent_runner_config=old_config,
                    new_agent_runner_config=new_config,
                    reason="user_changed_on_resume",
                )
                await self._store_v2.append([event])
                self._event_emitter.notify_persisted(event)

        await self._accept_legacy_run_action(run_id, LegacyRunAction.RESUME)
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def _run_event_sourced_worktree_reset(
        self,
        *,
        run_id: str,
        worktree_path: str | None,
        reset_type: str,
        reason: str,
        target_ref: str | None = None,
        branch_name: str | None = None,
        _worktree_lock_held: bool = False,
    ) -> None:
        if not _worktree_lock_held:
            ownership_path = worktree_path or f"missing-worktree:{run_id}"

            async def _owned_reset() -> None:
                await self._run_event_sourced_worktree_reset(
                    run_id=run_id,
                    worktree_path=worktree_path,
                    reset_type=reset_type,
                    reason=reason,
                    target_ref=target_ref,
                    branch_name=branch_name,
                    _worktree_lock_held=True,
                )

            await self._worktree_mutations.run(ownership_path, _owned_reset)
            return

        event_worktree_path = worktree_path or ""
        head_before = (
            await asyncio.to_thread(get_head_commit, Path(worktree_path)) if worktree_path else None
        )
        request_events = await handle_request_run_worktree_reset(
            RequestRunWorktreeResetCommand(
                run_id=run_id,
                worktree_path=event_worktree_path,
                reset_type=reset_type,
                target_ref=target_ref,
                branch_name=branch_name,
                head_before=head_before,
                reason=reason,
            ),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted(request_events[0])
        await commit_with_event_outbox(self._session)

        try:
            if not worktree_path:
                raise WorktreeResetError("", "run has no worktree_path")
            if reset_type == "discard_changes":
                result = await asyncio.to_thread(reset_worktree_changes, worktree_path)
            else:
                if target_ref is None:
                    raise WorktreeResetError(worktree_path, "target_ref is required")
                if branch_name is None:
                    raise WorktreeResetError(worktree_path, "branch_name is required")
                result = await asyncio.to_thread(
                    reset_worktree_to_ref,
                    worktree_path,
                    branch_name=branch_name,
                    target_ref=target_ref,
                )
        except WorktreeResetError as exc:
            failed_events = await handle_fail_run_worktree_reset(
                FailRunWorktreeResetCommand(
                    run_id=run_id,
                    worktree_path=event_worktree_path,
                    reset_type=reset_type,
                    error=str(exc),
                    target_ref=target_ref,
                    branch_name=branch_name,
                    head_before=head_before,
                    reason=reason,
                ),
                self._store_v2,
                self._session,
            )
            self._event_emitter.notify_persisted(failed_events[0])
            await commit_with_event_outbox(self._session)
            raise

        complete_events = await handle_complete_run_worktree_reset(
            CompleteRunWorktreeResetCommand(
                run_id=run_id,
                worktree_path=event_worktree_path,
                reset_type=reset_type,
                target_ref=target_ref,
                branch_name=branch_name,
                head_before=result.head_before,
                head_after=result.head_after,
                reason=reason,
            ),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted(complete_events[0])
        await commit_with_event_outbox(self._session)

    async def _run_event_sourced_worktree_commit(
        self,
        *,
        run_id: str,
        task_id: str,
        attempt_id: str | None,
        worktree_path: str,
        message: str,
        commit_type: str,
        reason: str,
        expected_tree_sha: str | None = None,
        _worktree_lock_held: bool = False,
    ) -> str | None:
        if not _worktree_lock_held:

            async def _owned_commit() -> str | None:
                return await self._run_event_sourced_worktree_commit(
                    run_id=run_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    worktree_path=worktree_path,
                    message=message,
                    commit_type=commit_type,
                    reason=reason,
                    expected_tree_sha=expected_tree_sha,
                    _worktree_lock_held=True,
                )

            return await self._worktree_mutations.run(worktree_path, _owned_commit)

        path = Path(worktree_path)
        if not path.exists() or not path.is_dir():
            head_before = None
        else:
            head_before = await asyncio.to_thread(get_head_commit, path)
        request_events = await handle_request_run_worktree_commit(
            RequestRunWorktreeCommitCommand(
                run_id=run_id,
                task_id=task_id,
                attempt_id=attempt_id,
                worktree_path=worktree_path,
                commit_type=commit_type,
                message=message,
                reason=reason,
                head_before=head_before,
            ),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted(request_events[0])
        await commit_with_event_outbox(self._session)

        if path.exists() and path.is_dir() and head_before is None:
            complete_events = await handle_complete_run_worktree_commit(
                CompleteRunWorktreeCommitCommand(
                    run_id=run_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    worktree_path=worktree_path,
                    commit_type=commit_type,
                    message=message,
                    created_commit=False,
                    reason=reason,
                    head_before=None,
                    head_after=None,
                    commit_sha=None,
                    accepted_tree_sha=expected_tree_sha,
                ),
                self._store_v2,
                self._session,
            )
            self._event_emitter.notify_persisted(complete_events[0])
            await commit_with_event_outbox(self._session)
            return None

        try:
            result = await asyncio.to_thread(
                commit_uncommitted_changes_or_raise,
                path,
                message,
                expected_tree_sha=expected_tree_sha,
            )
            if expected_tree_sha is not None:
                committed_tree_sha = await asyncio.to_thread(get_head_tree, path)
                if committed_tree_sha != expected_tree_sha:
                    raise WorktreeCommitError(
                        worktree_path,
                        "finalization commit tree differs from accepted graph content",
                    )
        except WorktreeCommitError as exc:
            failed_events = await handle_fail_run_worktree_commit(
                FailRunWorktreeCommitCommand(
                    run_id=run_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    worktree_path=worktree_path,
                    commit_type=commit_type,
                    message=message,
                    error=str(exc),
                    reason=reason,
                    head_before=head_before,
                ),
                self._store_v2,
                self._session,
            )
            self._event_emitter.notify_persisted(failed_events[0])
            await commit_with_event_outbox(self._session)
            raise

        complete_events = await handle_complete_run_worktree_commit(
            CompleteRunWorktreeCommitCommand(
                run_id=run_id,
                task_id=task_id,
                attempt_id=attempt_id,
                worktree_path=worktree_path,
                commit_type=commit_type,
                message=message,
                created_commit=result.created_commit,
                reason=reason,
                head_before=result.head_before,
                head_after=result.head_after,
                commit_sha=result.commit_sha,
                accepted_tree_sha=expected_tree_sha,
            ),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted(complete_events[0])
        await commit_with_event_outbox(self._session)
        return result.head_after

    async def recover_run(
        self,
        run_id: str,
        target_task_id: str,
        additional_attempts: int = 1,
        agent_runner_type: AgentRunnerType | None = None,
        agent_runner_config: dict[str, object] | None = None,
        preserve_checklist: bool = False,
        guidance: str | None = None,
        reset_branch: bool = True,
    ) -> RecoveryResult:
        """Recover a run by rewinding to a target task and pausing.

        Allowed when the run is FAILED or PAUSED. A common scenario for PAUSED:
        a task fails, the run continues to the next task in the step, and the
        user pauses the run to jump back to the failed task instead of waiting
        for the full step to complete.

        Recovery semantics:
        - FAILED or PAUSED runs can be recovered (other statuses -> 409 conflict)
        - Target task is moved to BUILDING with an extra attempt budget
        - Downstream tasks are reset to PENDING with cleared attempts
        - Downstream checklist items are reset to OPEN by default
        - Run is transitioned to PAUSED with pause_reason="recovered"
        """
        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.TRIGGER_RECOVERY
        )
        if _is_graph_run(run):
            raise InvalidTransitionError("graph lifecycle", "legacy task recovery")

        if additional_attempts < 0:
            raise ValueError("additional_attempts must be >= 0")

        now = self._clock.now()
        recovery_context = RecoverToTaskContext(
            now=now,
            new_attempt_id=str(uuid4()),
            additional_attempts=additional_attempts,
            guidance=guidance,
            preserve_checklist=preserve_checklist,
        )
        recovery_decision = decide_recover_to_task(
            run,
            target_task_id,
            recovery_context,
        )
        if not recovery_decision.accepted or recovery_decision.target_step_index is None:
            if recovery_decision.reason == "target task was not found":
                raise TaskNotFoundError(run_id, target_task_id)
            raise InvalidTransitionError(run.status.value, recovery_decision.reason or "recover")

        # Restore worktree to the commit before the target task's first attempt,
        # so the branch is in the same state as when the task was first queued.
        # When reset_branch=False the branch is left as-is ("carry on" mode).
        if reset_branch and run.worktree_path:
            target_ref = recovery_decision.restore_commit or run.source_branch
            if target_ref is not None:
                await self._run_event_sourced_worktree_reset(
                    run_id=run_id,
                    worktree_path=run.worktree_path,
                    reset_type="checkout_ref",
                    target_ref=target_ref,
                    branch_name=f"orchestrator/run-{run.id}",
                    reason="recovery_reset_branch",
                )
                # The reset receipt commits independently so Git ownership is
                # never held by an open database transaction. Reacquire the
                # writer and recompute from current task/attempt/step facts;
                # another recovery may have been accepted after that commit.
                run = await self._reserve_and_reload_task_action(
                    run_id, LegacyTaskRunAction.TRIGGER_RECOVERY
                )
                recovery_decision = decide_recover_to_task(run, target_task_id, recovery_context)
                if not recovery_decision.accepted or recovery_decision.target_step_index is None:
                    if recovery_decision.reason == "target task was not found":
                        raise TaskNotFoundError(run_id, target_task_id)
                    raise InvalidTransitionError(
                        run.status.value, recovery_decision.reason or "recover"
                    )

        recovered = recovery_decision.run
        target_task = self._find_task(recovered, target_task_id)
        active_attempt = target_task.attempts[-1]
        active_attempt.agent_runner_type = run.agent_runner_type
        active_attempt.agent_model = run.agent_runner_config.get("model")
        active_attempt.agent_settings = self._sanitize_agent_runner_config(run.agent_runner_config)
        events_to_emit: list[WorkflowEvent] = [
            event.model_copy(update={"task_snapshot": target_task.model_dump(mode="json")})
            if isinstance(event, TaskReverted) and event.task_id == target_task_id
            else event
            for event in recovery_decision.events
        ]

        old_agent = run.agent_runner_type
        old_agent_runner_config = run.agent_runner_config or {}
        new_agent = agent_runner_type if agent_runner_type is not None else old_agent
        new_agent_runner_config = (
            agent_runner_config if agent_runner_config is not None else old_agent_runner_config
        )
        if agent_runner_type is not None:
            recovered.agent_runner_type = agent_runner_type
        if agent_runner_config is not None:
            recovered.agent_runner_config = agent_runner_config

        if (
            old_agent != new_agent or old_agent_runner_config != new_agent_runner_config
        ) and new_agent is not None:
            events_to_emit.append(
                AgentChangedEvent(
                    timestamp=now,
                    run_id=run_id,
                    event_type="agent_changed",
                    old_agent=old_agent or AgentRunnerType.CLI_SUBPROCESS,
                    new_agent=new_agent,
                    old_agent_runner_config=old_agent_runner_config,
                    new_agent_runner_config=new_agent_runner_config,
                    reason="user_changed_on_recovery",
                )
            )

        status_facts = LegacyRunFacts(
            status=run.status,
            pause_reason=run.pause_reason,
            last_error=run.last_error,
            executable_runner=(
                recovered.agent_runner_type is not None
                and recovered.agent_runner_type != AgentRunnerType.RETIRED
            ),
            all_steps_complete=False,
        )
        status_decision = decide_legacy_run(
            status_facts,
            LegacyRunAction.RECOVER_TO_TASK,
            LegacyRunContext(now=now, recovery_target_valid=True),
        )
        if not status_decision.accepted:
            raise InvalidTransitionError(run.status.value, status_decision.reason or "recover")
        events_to_emit.append(
            legacy_run_event_from_decision(run_id, status_facts, status_decision, now)
        )
        recovered = recovered.model_copy(
            update={
                "status": status_decision.new_status,
                "pause_reason": status_decision.pause_reason,
                "last_error": status_decision.last_error,
                "completed_at": None,
                "updated_at": now,
            }
        )

        reserved = await self._session.execute(
            update(RunModel)
            .where(
                RunModel.id == run_id,
                RunModel.execution_mode == "legacy",
                RunModel.status == run.status.value,
                RunModel.current_step_index == run.current_step_index,
            )
            .values(status=run.status.value)
        )
        if cast(CursorResult[Any], reserved).rowcount != 1:
            raise InvalidTransitionError("stale recovery", "recover to task")
        await self._store_v2.append(events_to_emit)
        self._event_emitter.notify_persisted_batch(events_to_emit)
        await commit_with_event_outbox(self._session)

        return RecoveryResult(
            run_id=recovered.id,
            status=recovered.status.value,
            pause_reason=recovered.pause_reason,
            current_step_index=recovered.current_step_index,
        )

    def _checkout_on_branch(self, worktree_path: str, run_id: str, commit_sha: str) -> bool:
        """Move the run's branch to a commit without detaching HEAD."""
        import logging

        branch_name = f"orchestrator/run-{run_id}"
        try:
            reset_worktree_to_ref(
                worktree_path,
                branch_name=branch_name,
                target_ref=commit_sha,
            )
        except WorktreeResetError as exc:
            logging.getLogger(__name__).warning(
                f"Failed to checkout -B {branch_name} {commit_sha} in {worktree_path}: {exc}"
            )
            return False
        return True

    async def transition_backward(
        self, run_id: str, target_step_index: int, reason: str | None = None
    ) -> Run:
        """Transition backward to an earlier step.

        Args:
            run_id: The run ID
            target_step_index: The step index to transition to (must be < current_step_index)
            reason: Optional reason for the backward transition

        Returns:
            The updated run
        """
        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.TRANSITION_BACKWARD
        )
        engine, state, buffer = self._build_engine(run)
        engine.transition_backward(run_id, target_step_index, reason)
        return await self._persist(state, run_id, buffer)

    # --- Direct state operations ---

    async def get_run(self, run_id: str) -> Run:
        """Get a run by ID."""
        return await self._with_current_oversight(await self._repo.get(run_id))

    async def list_runs(self, limit: int | None = None) -> list[Run]:
        """List all runs, optionally limited to the most recent N runs."""
        return await self._with_current_oversight_for_runs(
            await self._repo.list_all(
                limit=limit, include_action_logs=False, include_routine_embedded=False
            )
        )

    async def list_runs_recent(self, hours: int) -> list[Run]:
        """List runs created within the last N hours."""
        return await self._with_current_oversight_for_runs(
            await self._repo.list_recent(
                hours, include_action_logs=False, include_routine_embedded=False
            )
        )

    async def list_repo_names(self) -> list[str]:
        """List unique repository names across all runs."""
        return await self._repo.list_repo_names()

    async def list_runs_by_repo(self, repo_name: str) -> list[Run]:
        """List runs for a repository."""
        return await self._with_current_oversight_for_runs(
            await self._repo.list_by_repo(
                repo_name, include_action_logs=False, include_routine_embedded=False
            )
        )

    async def list_runs_by_status(self, status: RunStatus) -> list[Run]:
        """List runs filtered by status."""
        return await self._with_current_oversight_for_runs(
            await self._repo.list_by_status(
                status, include_action_logs=False, include_routine_embedded=False
            )
        )

    async def list_runs_by_repo_and_status(self, repo_name: str, status: RunStatus) -> list[Run]:
        """List runs filtered by both repository and status."""
        return await self._with_current_oversight_for_runs(
            await self._repo.list_by_repo_and_status(
                repo_name,
                status,
                include_action_logs=False,
                include_routine_embedded=False,
            )
        )

    async def list_child_runs(self, parent_run_id: str) -> list[Run]:
        """List historical child runs linked by legacy parent_run_id."""
        await self._repo.get(parent_run_id)
        return await self._repo.list_child_runs(
            parent_run_id, include_action_logs=False, include_routine_embedded=False
        )

    async def _with_current_oversight(self, run: Run) -> Run:
        """Return stored run state without recomputing retired oversight facts."""
        return run

    async def _with_current_oversight_for_runs(self, runs: list[Run]) -> list[Run]:
        """Return stored run states without recomputing retired oversight facts."""
        return runs

    async def _resolve_run_completion_transition(
        self,
        run: Run,
        state: SessionStateManager,
        buffer: BufferingEmitter,
        *,
        old_status: RunStatus,
    ) -> None:
        """Apply the final run transition after step progression."""
        completion = decide_run_completion(run)
        if completion.action is not None:
            run = self._buffer_legacy_run_decision(
                run, buffer, completion.action, physical_stop_complete=True
            )
        elif run.status != old_status and not any(
            isinstance(event, RunStatusChanged) for event in buffer.events
        ):
            raise InvalidTransitionError(old_status.value, run.status.value)
        state.update_run(run)

    def _buffer_legacy_run_decision(
        self,
        run: Run,
        buffer: BufferingEmitter,
        action: LegacyRunAction,
        *,
        reason: str | None = None,
        error_detail: str | None = None,
        physical_stop_complete: bool = False,
    ) -> Run:
        """Apply a policy decision to the private snapshot before guarded batch append."""
        facts = LegacyRunFacts(
            status=run.status,
            pause_reason=run.pause_reason,
            last_error=run.last_error,
            executable_runner=(
                run.agent_runner_type is not None
                and run.agent_runner_type != AgentRunnerType.RETIRED
            ),
            all_steps_complete=(decide_run_completion(run).action == LegacyRunAction.COMPLETE),
        )
        now = self._clock.now()
        decision = decide_legacy_run(
            facts,
            action,
            LegacyRunContext(
                now=now,
                reason=reason,
                error_detail=error_detail,
                physical_stop_complete=physical_stop_complete,
            ),
        )
        if not decision.accepted:
            raise InvalidTransitionError(run.status.value, decision.reason or action.value)
        if decision.no_op:
            return run
        buffer.emit(legacy_run_event_from_decision(run.id, facts, decision, now))
        assert decision.new_status is not None
        changes: dict[str, Any] = {
            "status": decision.new_status,
            "pause_reason": decision.pause_reason,
            "last_error": decision.last_error,
        }
        if decision.new_status in {RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.COMPLETED}:
            changes["completed_at"] = now
        return run.model_copy(update=changes)

    @staticmethod
    def _legacy_run_facts(run: Run) -> LegacyRunFacts:
        """Derive typed policy facts without deciding a lifecycle action."""
        return LegacyRunFacts(
            status=run.status,
            pause_reason=run.pause_reason,
            last_error=run.last_error,
            executable_runner=(
                run.agent_runner_type is not None
                and run.agent_runner_type != AgentRunnerType.RETIRED
            ),
            all_steps_complete=(decide_run_completion(run).action == LegacyRunAction.COMPLETE),
        )

    def _is_oversight_parent_run(self, run: Run) -> bool:
        """Legacy oversight parent behavior is retired."""
        _ = run
        return False

    async def wait_for_run_lifecycle(
        self, run_id: str, timeout_seconds: float
    ) -> RunLifecycleReadback:
        """Wait on the lifecycle owner selected by the run's execution mode."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while True:
            run = await self._repo.get(run_id)
            if _is_graph_run(run):
                view = await read_graph_lifecycle_view(self._session, run_id)
                status = view.status
                pause_reason = view.pause_reason
                last_error = view.last_error
            else:
                status = run.status.value
                pause_reason = run.pause_reason
                last_error = run.last_error
            terminal = status in {"completed", "failed", "cancelled"}
            meaningful = terminal or status in {"paused", "blocked", "finalization_failed"}
            result = RunLifecycleReadback(
                run_id=run_id,
                status=status,
                pause_reason=pause_reason,
                last_error=last_error,
                terminal=terminal,
                meaningful_state=meaningful,
            )
            if meaningful or loop.time() >= deadline:
                return result
            await asyncio.sleep(0.25)

    async def wait_for_run_terminal(self, run_id: str, timeout_seconds: float) -> Run:
        """Retain the historical long poll for legacy workflow callers."""
        initial = await self._repo.get(run_id)
        if _is_graph_run(initial):
            raise InvalidTransitionError("graph lifecycle", "legacy wait")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while True:
            run = await self._repo.get(run_id)
            if run.status in (
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
                RunStatus.PAUSED,
            ):
                return run
            if loop.time() >= deadline:
                return run
            await asyncio.sleep(0.25)

    async def collect_run_evidence(self, run_id: str) -> list[dict[str, Any]]:
        """The retired super-parent evidence collector no longer scans worktrees."""
        await self._repo.get(run_id)
        return []

    async def collect_validated_run_evidence(
        self,
        run_id: str,
        *,
        expected_slice_id: str | None = None,
        expected_routine_id: str | None = None,
    ) -> dict[str, Any]:
        """Collect run evidence with valid bundles separated from validation failures."""
        _ = (expected_slice_id, expected_routine_id)
        evidence: list[dict[str, Any]] = await self.collect_run_evidence(run_id)
        invalid_evidence: list[dict[str, Any]] = []
        return {
            "run_id": run_id,
            "evidence": evidence,
            "invalid_evidence": invalid_evidence,
        }

    async def get_task(self, run_id: str, task_id: str) -> TaskState:
        """Get a task by run ID and task ID."""
        run = await self._repo.get(run_id)
        state = SessionStateManager()
        state.add_run(run)
        return state.get_task(run_id, task_id)

    async def create_run(self, run: Run) -> Run:
        """Persist a new run.

        Best-effort records ``run.intended_seed_sha`` as the source branch's
        current HEAD SHA, so that worktree seeding later can detect if the
        clone it seeds from has fallen behind what was visible right now (the
        stale-base failure mode). Resolution failures (missing repo, unknown
        branch, no global_config) never block run creation; the field is
        simply left null.
        """
        if run.intended_seed_sha is None and run.repo_name and run.source_branch:
            run.intended_seed_sha = self._resolve_intended_seed_sha(
                run.repo_name, run.source_branch
            )
        await handle_create_run(
            build_create_run_command(run),
            self._store_v2,
            self._session,
        )
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run.id)

    def _resolve_intended_seed_sha(self, repo_name: str, source_branch: str) -> str | None:
        """Best-effort resolve the source branch's current HEAD SHA.

        Returns None (never raises) if global_config is unavailable or the
        repo/branch cannot be resolved.
        """
        if self._global_config is None:
            return None
        try:
            repo_path = self._global_config.paths.get_repos_path() / repo_name
            return resolve_branch_sha(repo_path, source_branch)
        except Exception:
            import logging

            logging.getLogger(__name__).warning(
                "Failed to resolve intended_seed_sha for repo=%s branch=%s",
                repo_name,
                source_branch,
                exc_info=True,
            )
            return None

    async def set_worktree_path(
        self, run_id: str, worktree_path: str, source_branch_sha: str | None = None
    ) -> Run:
        """Set the worktree path on a run after worktree creation."""
        await handle_update_run_worktree(
            UpdateRunWorktreeCommand(
                run_id=run_id,
                worktree_path=worktree_path,
                source_branch_sha=source_branch_sha,
            ),
            self._store_v2,
            self._session,
        )
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def request_worktree_creation(
        self, run_id: str, repo_name: str, source_branch: str
    ) -> Run:
        """Record that worktree setup is being attempted for a run."""
        await handle_request_run_worktree_creation(
            RequestRunWorktreeCreationCommand(
                run_id=run_id,
                repo_name=repo_name,
                source_branch=source_branch,
            ),
            self._store_v2,
            self._session,
        )
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def request_worktree_reset(
        self,
        run_id: str,
        *,
        worktree_path: str,
        reset_type: str,
        target_ref: str | None = None,
        branch_name: str | None = None,
        head_before: str | None = None,
        reason: str | None = None,
    ) -> Run:
        """Record that a destructive worktree reset is being attempted."""
        await handle_request_run_worktree_reset(
            RequestRunWorktreeResetCommand(
                run_id=run_id,
                worktree_path=worktree_path,
                reset_type=reset_type,
                target_ref=target_ref,
                branch_name=branch_name,
                head_before=head_before,
                reason=reason,
            ),
            self._store_v2,
            self._session,
        )
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def complete_worktree_reset(
        self,
        run_id: str,
        *,
        worktree_path: str,
        reset_type: str,
        target_ref: str | None = None,
        branch_name: str | None = None,
        head_before: str | None = None,
        head_after: str | None = None,
        reason: str | None = None,
    ) -> Run:
        """Record that a destructive worktree reset completed."""
        await handle_complete_run_worktree_reset(
            CompleteRunWorktreeResetCommand(
                run_id=run_id,
                worktree_path=worktree_path,
                reset_type=reset_type,
                target_ref=target_ref,
                branch_name=branch_name,
                head_before=head_before,
                head_after=head_after,
                reason=reason,
            ),
            self._store_v2,
            self._session,
        )
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def fail_worktree_reset(
        self,
        run_id: str,
        *,
        worktree_path: str,
        reset_type: str,
        error: str,
        target_ref: str | None = None,
        branch_name: str | None = None,
        head_before: str | None = None,
        reason: str | None = None,
    ) -> Run:
        """Record a destructive worktree reset failure and keep the run paused."""
        message = f"Worktree reset failed: {error}"
        await handle_fail_run_worktree_reset(
            FailRunWorktreeResetCommand(
                run_id=run_id,
                worktree_path=worktree_path,
                reset_type=reset_type,
                error=message,
                target_ref=target_ref,
                branch_name=branch_name,
                head_before=head_before,
                reason=reason,
            ),
            self._store_v2,
            self._session,
        )
        await self._accept_legacy_run_action(
            run_id,
            LegacyRunAction.WORKTREE_RESET_FAILED,
            error_detail=message,
        )
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def fail_worktree_creation(self, run_id: str, error: str) -> Run:
        """Record worktree setup failure and keep the run out of ACTIVE."""
        run = await self._repo.get(run_id)
        message = f"Worktree setup failed before agent spawn: {error}"
        await handle_fail_run_worktree_creation(
            FailRunWorktreeCreationCommand(run_id=run_id, error=message),
            self._store_v2,
            self._session,
        )
        if _is_graph_run(run):
            # Graph start/resume owns its pending obligation and blocked receipt.
            # The workflow status row is compatibility metadata, not graph policy.
            await commit_with_event_outbox(self._session)
            return await self._repo.get(run_id)
        await self._accept_legacy_run_action(
            run_id,
            LegacyRunAction.WORKTREE_SETUP_FAILED,
            error_detail=message,
        )
        await commit_with_event_outbox(self._session)
        return await self._repo.get(run_id)

    async def delete_run(self, run_id: str) -> None:
        """Delete a run."""
        if self._artifact_gc is None:
            raise ArtifactGarbageCollectionConfigurationError(
                "Artifact garbage collection must be configured before deleting a run"
            )
        deleted_run = await self._repo.get(run_id)
        events = await handle_delete_run(
            DeleteRunCommand(run_id=run_id),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted(events[0])
        await commit_with_event_outbox(self._session)
        graph_store = GraphEventStore(self._session)
        await self._artifact_gc.collect_after_delete(
            deleted_run,
            graph_store,
            self._clock.now(),
        )

    # --- Helper methods ---

    def _find_task(self, run: Run, task_id: str) -> TaskState:
        """Find a task in a run by task_id.

        Raises:
            TaskNotFoundError: If task is not found in the run.
        """
        for step in run.steps:
            for task in step.tasks:
                if task.id == task_id:
                    return task
        raise TaskNotFoundError(run.id, task_id)

    def _find_step_for_task(self, run: Run, task_id: str) -> "StepState":
        """Find the step containing a task.

        Raises:
            TaskNotFoundError: If task is not found in the run.
        """
        for step in run.steps:
            for task in step.tasks:
                if task.id == task_id:
                    return step
        raise TaskNotFoundError(run.id, task_id)

    @staticmethod
    def _require_task_action_admission(run: Run, action: LegacyTaskRunAction) -> None:
        if run.execution_mode != "legacy":
            raise InvalidTransitionError("graph lifecycle", action.value)
        decision = decide_legacy_task_run_admission(run.status, action)
        if not decision.accepted:
            raise InvalidTransitionError(run.status.value, decision.reason or action.value)

    async def _reserve_and_reload_task_action(
        self, run_id: str, action: LegacyTaskRunAction
    ) -> Run:
        """Reserve the writer, then load every decision input from current rows."""
        await reserve_legacy_task_run(self._session, run_id, action)
        self._session.expire_all()
        return await self._repo.get(run_id)

    async def _reserve_and_reload_legacy_run(self, run_id: str) -> Run:
        """Acquire the legacy run writer reservation before loading decision facts."""
        reserved = await self._session.execute(
            update(RunModel)
            .where(RunModel.id == run_id, RunModel.execution_mode == "legacy")
            .values(updated_at=RunModel.updated_at)
        )
        if cast(CursorResult[Any], reserved).rowcount != 1:
            raise InvalidTransitionError("graph or missing run", "legacy run decision")
        self._session.expire_all()
        return await self._repo.get(run_id)

    async def reserve_legacy_resume_rearm(self, run_id: str) -> Run:
        """Hold the legacy writer while the consumer decides physical rearming."""
        return await self._reserve_and_reload_legacy_run(run_id)

    async def reserve_legacy_manual_skip_rearm(self, run_id: str) -> Run:
        """Hold the writer while checking the accepted manual-skip progression."""
        return await self._reserve_and_reload_legacy_run(run_id)

    async def _latest_legacy_status_position(self, run_id: str) -> int | None:
        """Identify the accepted lifecycle episode, including same-value repeats."""
        return next(
            (
                stored.position
                for stored in reversed(await self._store_v2.get_stream(run_id))
                if stored.event_type == "run_status_changed"
            ),
            None,
        )

    # --- Recovery methods ---

    def _find_task_config_for_task(self, run: Run, task: TaskState) -> TaskConfig | None:
        """Find the TaskConfig for a task from the run's routine_embedded.

        Args:
            run: The run containing the routine configuration.
            task: The task state to find config for.

        Returns:
            The TaskConfig, or None if not found.
        """
        if run.routine_embedded is None:
            return None
        routine_config = RoutineConfig.model_validate(run.routine_embedded)
        return find_task_config(routine_config, task.config_id)
