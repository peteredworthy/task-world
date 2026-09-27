"""Async workflow service wiring WorkflowEngine to persistent storage."""

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Awaitable, Callable
from typing import Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config.enums import (
    AgentRunnerType,
    ChecklistStatus,
    GateType,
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
    AttemptModel,
    ClarificationRequestModel,
    RunModel,
    RunRepository,
    SqliteEventStore,
    TaskModel,
    commit_with_event_outbox,
    create_wired_event_store_v2,
    rollback_with_event_outbox,
)
from orchestrator.workflow import (
    CompleteRunWorktreeCommitCommand,
    CompleteRunWorktreeResetCommand,
    DeleteRunCommand,
    FailRunWorktreeCommitCommand,
    FailRunWorktreeResetCommand,
    RecordClarificationRequestCommand,
    RecordTaskRevertedCommand,
    RequestRunWorktreeCommitCommand,
    RequestRunWorktreeCreationCommand,
    RequestRunWorktreeResetCommand,
    SetChecklistGradeCommand,
    ApplyLegacyRunAction,
    LegacyRunAction,
    UpdateChecklistItemCommand,
    UpdateLatestAttemptCommand,
    UpdateParentOversightFactsCommand,
    UpdateRunWorktreeCommand,
    FailRunWorktreeCreationCommand,
    handle_complete_run_worktree_commit,
    handle_create_run,
    handle_complete_run_worktree_reset,
    handle_delete_run,
    handle_fail_run_worktree_commit,
    handle_fail_run_worktree_creation,
    handle_fail_run_worktree_reset,
    handle_record_clarification_request,
    handle_record_task_reverted,
    handle_request_run_worktree_commit,
    handle_request_run_worktree_creation,
    handle_request_run_worktree_reset,
    handle_set_checklist_grade,
    handle_legacy_run_action,
    handle_update_checklist_item,
    handle_update_latest_attempt,
    handle_update_parent_oversight_facts,
    handle_update_run_worktree,
)
from orchestrator.workflow.artifacts import observe_step_artifact_conditions
from orchestrator.workflow.commands.attempt_and_fanout import (
    CreateFanOutChildrenCommand,
    CreateTaskAttemptCommand,
    ResetFanOutChildrenCommand,
    RetryFanOutChildCommand,
    handle_create_fan_out_children,
    handle_create_task_attempt,
    handle_reset_fan_out_children,
    handle_retry_fan_out_child,
)
from orchestrator.workflow.commands.status_mutations import (
    StartFanOutParentCommand,
    handle_start_fan_out_parent,
)
from orchestrator.workflow.commands.clarifications import (
    RecordApprovalDecisionCommand,
    RecordClarificationResponseCommand,
    handle_record_approval_decision,
    handle_record_clarification_response,
)
from orchestrator.workflow.worktree_mutations import WorktreeMutationCoordinator
from orchestrator.state.models import ChecklistItem, Run, StepState, TaskState
from orchestrator.state.session import SessionStateManager
from orchestrator.state.errors import (
    ChecklistItemNotFoundError,
    RunNotFoundError,
    TaskNotFoundError,
)
from orchestrator.workflow.agent.auto_verify import (
    AutoVerifyResult,
    AutoVerifyRunner,
    evaluate_auto_verify,
    has_crashes,
    run_auto_verify,
)
from orchestrator.workflow.agent.clarifications import (
    ClarificationAnswer,
    ClarificationConflictError,
    ClarificationQuestion,
    ClarificationRequest,
    ClarificationResponse,
    ClarificationValidationError,
    CompressedDecisions,
    build_artifact_header,
    compress_clarifications,
    decisions_from_config,
    format_clarification_artifact,
    resolve_worktree_artifact_path,
    validate_clarification_answers,
    validate_clarification_questions,
)
from orchestrator.workflow.engine import Clock, WorkflowEngine, decide_actionable_task
from orchestrator.workflow.agent.prompts import generate_builder_prompt, generate_recovery_prompt
from orchestrator.workflow.agent.templates import resolve_template
from orchestrator.workflow.engine.errors import (
    GateBlockedError,
    InvalidTransitionError,
    RetiredAgentRunnerError,
    SupersededFanOutAttemptError,
)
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
    ApprovalDecision,
    AutoVerifyCompleted,
    BufferingEmitter,
    ChildCompleted,
    ChildFailed,
    ChildSpawned,
    FanOutCompleted,
    FanOutSpawned,
    RunStatusChanged,
    TaskReverted,
    TaskStatusChanged,
    WorkflowEvent,
)
from orchestrator.workflow.locks import LockManager
from orchestrator.workflow.engine.transitions import (
    FanOutExpansionFacts,
    RecoverToTaskContext,
    StepDecisionContext,
    StepFailureDisposition,
    TaskAction,
    TaskDecisionContext,
    TransitionResult,
    decide_task_transition,
    decide_fan_out_expansion,
    decide_recover_to_task,
    decide_run_completion,
    decide_step_progression,
    legacy_task_event_from_decision,
)
from orchestrator.workflow.legacy_policy import (
    LegacyRunContext,
    LegacyRunFacts,
    LegacyRecoveryObservation,
    LegacyNoTaskReason,
    LegacyRuntimeObservation,
    LegacyTaskRunAction,
    decide_start_fan_out_parent,
    has_fan_out_parent_role,
    decide_legacy_run,
    decide_legacy_recovery_consequence,
    decide_legacy_run_request,
    decide_legacy_clarification_continuation,
    decide_legacy_runtime_observation,
    decide_legacy_task_run_admission,
    legacy_run_event_from_decision,
)
from orchestrator.workflow.commands.task_run_admission import reserve_legacy_task_run
from orchestrator.workflow.completion import handle_run_completion
from orchestrator.workflow.delegation import (
    DelegateCommand,
    DelegateResultEnvelope,
    DelegatedWork,
    DelegationDecision,
    DelegationRecorder,
    FanOutDelegationPolicy,
    build_fan_out_facts,
    work_from_fan_out_child,
)
from orchestrator.workflow.legacy_run_facts import durable_parent_oversight_patch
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
    """Result of a run recovery operation.

    Returned by WorkflowService.recover_run(); translated to RecoverResponse
    by the API layer (api/routers/runs.py).
    """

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


def _resolve_working_path(run: Run) -> Path | None:
    """Resolve the working directory for auto-verify commands from the run.

    Uses worktree_path if available. Returns None if not set or not a valid directory.
    """
    if run.worktree_path:
        p = Path(run.worktree_path)
        if p.is_dir():
            return p
    return None


def _is_graph_run(run: Run) -> bool:
    """True for runs executed by the graph kernel (vs the legacy workflow)."""
    return getattr(run, "execution_mode", "legacy") == "graph"


def ensure_executable_agent_runner(
    current_agent_runner_type: AgentRunnerType | None,
    replacement_agent_runner_type: AgentRunnerType | None = None,
) -> None:
    """Reject retired execution unless an active replacement is explicit."""
    if current_agent_runner_type is None and replacement_agent_runner_type is None:
        raise InvalidTransitionError("no selected runner", "start or resume")
    if replacement_agent_runner_type == AgentRunnerType.RETIRED:
        raise RetiredAgentRunnerError(replacement_agent_runner_type.value)
    if (
        current_agent_runner_type == AgentRunnerType.RETIRED
        and replacement_agent_runner_type is None
    ):
        raise RetiredAgentRunnerError(current_agent_runner_type.value)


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
        auto_verify_runner: AutoVerifyRunner | None = None,
        lock_manager: LockManager | None = None,
        global_config: GlobalConfig | None = None,
        env_lifecycle: EnvFileLifecycle | None = None,
        signal_transport: SignalTransport | None = None,
        fan_out_policy: FanOutDelegationPolicy | None = None,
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
        self._auto_verify_runner = auto_verify_runner
        self._lock_manager = lock_manager
        self._global_config = global_config
        self._env_lifecycle = env_lifecycle
        self._signal_transport = signal_transport
        self._fan_out_policy = fan_out_policy or FanOutDelegationPolicy()
        self._delegation_recorder = DelegationRecorder(self._clock)
        self._artifact_gc = artifact_gc
        self._worktree_mutations = worktree_mutations or WorktreeMutationCoordinator()
        self._event_outbox_commit = event_outbox_commit

    async def _update_parent_oversight_facts(
        self,
        run_id: str,
        state: dict[str, Any],
    ) -> None:
        """Persist only durable workflow-owned oversight facts."""
        patch = durable_parent_oversight_patch(state)
        await handle_update_parent_oversight_facts(
            UpdateParentOversightFactsCommand(run_id=run_id, patch=patch),
            self._store_v2,
            self._session,
        )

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
        from orchestrator.db import RunLifecycleProjector

        projector = RunLifecycleProjector()
        transport = EventSignalTransport(self._store_v2, projector)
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

    async def expand_fan_out_task(self, run_id: str, task_id: str) -> list[TaskState]:
        """Expand a fan-out task into parallel child tasks.

        1. Load run, find parent task and its TaskConfig
        2. Resolve input_glob in the worktree
        3. For each matching file, create a child TaskState
        4. Add children to the step's task list
        5. Set parent status to FAN_OUT_RUNNING
        6. Persist and return children

        Returns:
            List of newly created child TaskState objects
        """
        import glob as glob_mod
        import logging

        from orchestrator.workflow.agent.templates import derive_output_path

        logger = logging.getLogger(__name__)

        run = await self._repo.get(run_id)
        routine_config = (
            RoutineConfig.model_validate(run.routine_embedded)
            if run.routine_embedded is not None
            else None
        )

        # Find the parent task state and its step
        parent_task: TaskState | None = None
        parent_step: StepState | None = None
        step_config_id: str | None = None
        for step in run.steps:
            for task in step.tasks:
                if task.id == task_id:
                    parent_task = task
                    parent_step = step
                    step_config_id = step.config_id
                    break
            if parent_task is not None:
                break

        if parent_task is None or parent_step is None:
            raise TaskNotFoundError(run_id, task_id)

        task_config = (
            find_task_config(routine_config, parent_task.config_id, step_config_id)
            if routine_config is not None
            else None
        )
        existing_children = self._fan_out_children_for_parent(run, parent_task.id)
        has_accepted_expansion = any(
            event.event_type == "fan_out_children_created"
            and json.loads(event.payload).get("parent_task_id") == parent_task.id
            for event in await self._store_v2.get_stream(run_id)
        )
        expansion = decide_fan_out_expansion(
            FanOutExpansionFacts(
                execution_mode=run.execution_mode,
                run_status=run.status,
                parent_status=parent_task.status,
                parent_is_root=parent_task.parent_task_id is None,
                step_matches=parent_step.id in {step.id for step in run.steps},
                has_routine=routine_config is not None,
                has_fan_out_config=task_config is not None and task_config.fan_out is not None,
                has_worktree=bool(run.worktree_path),
                has_accepted_expansion=has_accepted_expansion,
                existing_child_ids=tuple(child.id for child in existing_children),
            )
        )
        if not expansion.accepted:
            raise InvalidTransitionError(parent_task.status.value, expansion.reason or "expand")
        if expansion.no_op:
            facts, works = build_fan_out_facts(parent_task, existing_children)
            duplicate_decision = self._fan_out_policy.reduce(facts.model_dump(), works, {})
            oversight_state = self._delegation_recorder.record_decision(
                run.oversight_state,
                duplicate_decision,
            )
            await self._update_parent_oversight_facts(run.id, oversight_state)
            await commit_with_event_outbox(self._session)
            return existing_children

        assert task_config is not None and task_config.fan_out is not None
        fan_out = task_config.fan_out
        worktree_path = run.worktree_path
        assert worktree_path is not None

        # Template variables from run config
        variables: dict[str, str] = {k: str(v) for k, v in run.config.items() if v is not None}

        # Resolve input_glob template variables (e.g. {{feature}}) before globbing
        resolved_glob = resolve_template(fan_out.input_glob, variables=variables)
        pattern = str(Path(worktree_path) / resolved_glob)
        matched_files = sorted(glob_mod.glob(pattern, recursive=True))

        if not matched_files:
            logger.warning(
                f"Run {run_id}: fan-out task {task_id}: no files matched "
                f"glob '{resolved_glob}' in {worktree_path}"
            )

        # Create child tasks
        children: list[TaskState] = []
        for index, abs_path in enumerate(matched_files):
            # Convert to relative path within worktree
            rel_path = str(Path(abs_path).relative_to(worktree_path))
            output_path = derive_output_path(fan_out.output_pattern, rel_path, variables)
            input_name = Path(rel_path).name

            from orchestrator.state._utils import generate_id

            child = TaskState(
                id=generate_id(),
                config_id=f"{parent_task.config_id}_fan_{index}",
                title=f"{parent_task.title} [{input_name}]",
                status=TaskStatus.PENDING,
                max_attempts=fan_out.max_attempts,
                has_verification=False,
                parent_task_id=parent_task.id,
                fan_out_index=index,
                fan_out_input=rel_path,
                fan_out_output=output_path,
                child_id=generate_id(),  # Stable UUID for this child (durable across restarts)
            )
            children.append(child)

        # Persist children directly so concurrent child updates don't rewrite the full run graph.
        created_events = await handle_create_fan_out_children(
            CreateFanOutChildrenCommand(
                run_id=run_id,
                step_id=parent_step.id,
                parent_task_id=task_id,
                children=[
                    {
                        "id": child.id,
                        "config_id": child.config_id,
                        "title": child.title,
                        "complexity": child.complexity or "standard",
                        "order_index": child.fan_out_index
                        if child.fan_out_index is not None
                        else i,
                        "checklist": [item.model_dump(mode="json") for item in child.checklist],
                        "max_attempts": child.max_attempts,
                        "has_verification": child.has_verification,
                        "fan_out_index": child.fan_out_index,
                        "fan_out_input": child.fan_out_input,
                        "fan_out_output": child.fan_out_output,
                        "child_id": child.child_id,
                    }
                    for i, child in enumerate(children)
                ],
            ),
            self._store_v2,
            self._session,
        )
        if not created_events:
            await self._session.rollback()
            current = await self._repo.get(run_id)
            return self._fan_out_children_for_parent(current, task_id)
        if not children:
            await handle_start_fan_out_parent(
                StartFanOutParentCommand(run_id=run_id, task_id=task_id),
                self._store_v2,
                self._session,
            )
        await commit_with_event_outbox(self._session)

        refreshed_run = await self._repo.get(run_id)
        refreshed_parent = self._find_task(refreshed_run, task_id)
        refreshed_children = self._fan_out_children_for_parent(refreshed_run, task_id)
        facts, works = build_fan_out_facts(refreshed_parent, refreshed_children)
        oversight_state = self._delegation_recorder.record_decision(
            refreshed_run.oversight_state,
            self._fan_out_policy.reduce(facts.model_dump(), works, {}),
        )
        oversight_state = self._record_fan_out_child_launches(
            oversight_state,
            refreshed_children,
        )
        await self._update_parent_oversight_facts(run_id, oversight_state)
        await commit_with_event_outbox(self._session)

        # Emit FanOutSpawned parent aggregation event + ChildSpawned per-child events.
        # Commit immediately so the write transaction is closed before concurrent child execution.
        if children:
            events_to_emit = [
                FanOutSpawned(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    event_type="fan_out_spawned",
                    parent_task_id=task_id,
                    child_count=len(children),
                )
            ] + [
                ChildSpawned(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    event_type="child_spawned",
                    parent_task_id=task_id,
                    child_task_id=child.id,
                    child_id=child.child_id or "",
                    fan_out_index=child.fan_out_index or 0,
                    fan_out_input=child.fan_out_input,
                )
                for child in children
            ]
            await self._event_emitter.emit_batch(events_to_emit)
            await commit_with_event_outbox(self._session)

        logger.info(
            f"Run {run_id}: expanded fan-out task {task_id} into "
            f"{len(children)} children from glob '{fan_out.input_glob}'"
        )

        return children

    async def complete_fan_out_parent(
        self,
        run_id: str,
        task_id: str,
        *,
        all_passed: bool,
        to_verifying: bool = False,
    ) -> None:
        """Transition a fan-out parent task after all children finish.

        Uses event-sourced parent status, step completion, and run pause
        updates to keep events_v2 replay aligned with the live read model.

        Args:
            run_id: The run ID
            task_id: The parent task ID (must be FAN_OUT_RUNNING)
            all_passed: True if all children completed successfully
            to_verifying: If True and all_passed, move to VERIFYING (for outer LLM verifier)
        """
        import logging

        logger = logging.getLogger(__name__)

        # Reserve the run writer before loading any child outcome. Reset and
        # aggregation therefore serialize on the same guarded boundary, and
        # the identity map is expired before the decision snapshot is built.
        run_snapshot = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.COMPLETE_FAN_OUT_PARENT
        )
        parent_step_snapshot: StepState | None = None
        for step in run_snapshot.steps:
            if any(task.id == task_id for task in step.tasks):
                parent_step_snapshot = step
                break
        if parent_step_snapshot is None:
            raise TaskNotFoundError(run_id, task_id)
        parent_snapshot = self._find_task(run_snapshot, task_id)
        old_status_value = parent_snapshot.status.value
        child_snapshots = self._fan_out_children_for_parent(run_snapshot, task_id)
        observed_all_passed = all(child.status == TaskStatus.COMPLETED for child in child_snapshots)
        children_terminal = all(
            child.status in {TaskStatus.COMPLETED, TaskStatus.FAILED} for child in child_snapshots
        )
        now = self._clock.now()
        task_decision = decide_task_transition(
            parent_snapshot,
            TaskAction.FAN_OUT_VERIFY if to_verifying else TaskAction.FAN_OUT_COMPLETE,
            TaskDecisionContext(
                now=now,
                fan_out_all_passed=observed_all_passed,
                fan_out_children_terminal=children_terminal,
            ),
        )
        if task_decision.no_op:
            return
        facts, works = build_fan_out_facts(parent_snapshot, child_snapshots)
        aggregation_decision = self._fan_out_policy.reduce(facts.model_dump(), works, {})
        run_oversight_state = self._delegation_recorder.record_decision(
            run_snapshot.oversight_state,
            aggregation_decision,
        )
        if aggregation_decision.kind == "wait":
            await self._update_parent_oversight_facts(run_id, run_oversight_state)
            await commit_with_event_outbox(self._session)
            return
        if aggregation_decision.kind == "review":
            await self._update_parent_oversight_facts(run_id, run_oversight_state)
            await commit_with_event_outbox(self._session)
            raise InvalidTransitionError(
                old_status_value,
                "complete_fan_out_parent (fan-out state requires review)",
            )
        if not children_terminal or observed_all_passed != all_passed:
            raise InvalidTransitionError("child evidence", "complete fan-out parent")
        if not task_decision.accepted:
            raise InvalidTransitionError(
                parent_snapshot.status.value,
                task_decision.reason or "complete fan-out parent",
            )
        new_status = task_decision.task.status
        metadata = task_decision.delegation_metadata
        assert metadata is not None
        oversight_decision = DelegationDecision(
            kind=metadata.kind,
            reason=metadata.reason,
            stable_state=metadata.stable_state,
            payload={"new_status": metadata.new_status.value}
            if metadata.new_status is not None
            else {},
        )
        for child_snapshot in child_snapshots:
            run_oversight_state = self._record_fan_out_child_terminal_result(
                run_oversight_state,
                child_snapshot,
            )
        run_oversight_state = self._delegation_recorder.record_result(
            run_oversight_state,
            DelegateResultEnvelope(
                work_id=task_id,
                generation=parent_snapshot.current_attempt,
                terminal_status="completed" if all_passed else "failed",
                outcome=oversight_decision.reason,
                validation_status="valid",
                integration_ready=all_passed,
                reasons=() if all_passed else ("fan_out_child_failed",),
            ),
            oversight_decision,
        )
        await self._update_parent_oversight_facts(run_id, run_oversight_state)

        # Fetch child counts for the FanOutCompleted event via a targeted query.
        completed_count, failed_count = await self._repo.count_fan_out_children(task_id)

        # Emit all events (persisted via event store in the same transaction).
        reserved = await self._session.execute(
            update(TaskModel)
            .where(
                TaskModel.id == task_id,
                TaskModel.status == parent_snapshot.status.value,
                TaskModel.current_attempt == parent_snapshot.current_attempt,
            )
            .values(current_attempt=parent_snapshot.current_attempt)
        )
        if cast(CursorResult[Any], reserved).rowcount != 1:
            raise InvalidTransitionError("stale fan-out parent", "complete fan-out parent")

        events_to_emit: list[Any] = [
            legacy_task_event_from_decision(run_id, parent_snapshot, task_decision, now),
            FanOutCompleted(
                timestamp=now,
                run_id=run_id,
                event_type="fan_out_completed",
                parent_task_id=task_id,
                all_passed=all_passed,
                completed_count=completed_count,
                failed_count=failed_count,
            ),
        ]

        # The step owner decides whether the parent update completes the step;
        # a terminal fan-out parent is insufficient while any sibling remains.
        progression_input = run_snapshot.model_copy(deep=True)
        progression_step = self._find_step_for_task(progression_input, task_id)
        progression_step.tasks = [
            task_decision.task if item.id == task_id else item for item in progression_step.tasks
        ]
        routine_config = (
            RoutineConfig.model_validate(progression_input.routine_embedded)
            if progression_input.routine_embedded is not None
            else None
        )
        progression = decide_step_progression(
            progression_input,
            routine_config=routine_config,
            context=StepDecisionContext(
                now=now,
                identity_seed=f"{run_id}:{task_id}:fan_out_parent",
                run_config=progression_input.config,
                artifact_conditions=await observe_step_artifact_conditions(
                    progression_input.worktree_path
                ),
                failure_reason="fan_out_child_failed",
                failure_disposition=StepFailureDisposition.PAUSE_FOR_INTERVENTION,
            ),
        )
        events_to_emit.extend(progression.events)

        await self._event_emitter.emit_batch(events_to_emit)
        if progression.run_action is not None:
            await self._accept_legacy_run_action(
                run_id,
                progression.run_action,
                reason=progression.run_reason,
                physical_stop_complete=True,
            )
        await commit_with_event_outbox(self._session)

        logger.info(
            f"Run {run_id}: fan-out parent {task_id} transitioned "
            f"from {old_status_value} to {new_status.value}"
        )

    async def reset_fan_out_children(self, run_id: str, parent_task_id: str) -> None:
        """Reset all children of a fan-out parent to PENDING for re-execution.

        Also sets the parent task status to FAN_OUT_RUNNING.
        """
        run_before = await self._repo.get(run_id)
        retry_children = [
            child
            for child in self._fan_out_children_for_parent(run_before, parent_task_id)
            if child.status == TaskStatus.FAILED
        ]
        await handle_reset_fan_out_children(
            ResetFanOutChildrenCommand(run_id=run_id, parent_task_id=parent_task_id),
            self._store_v2,
            self._session,
        )
        if retry_children:
            run_after = await self._repo.get(run_id)
            state = dict(run_after.oversight_state)
            for child in retry_children:
                state = self._record_fan_out_child_retry(state, child)
            await self._update_parent_oversight_facts(run_id, state)
        await commit_with_event_outbox(self._session)

    async def retry_fan_out_child(self, run_id: str, child_task_id: str) -> Run:
        """Retry a single failed fan-out child task.

        Resets the child to PENDING, parent to FAN_OUT_RUNNING, and the step
        to not-completed.  If the run has advanced past the fan-out step,
        rewinds current_step_index.  If the run is active, pauses it so the
        executor cleanly restarts from the correct step on resume.

        Uses targeted SQL updates (not a full run merge) to avoid clobbering
        concurrent fan-out child sessions.

        Returns the updated run.
        """
        run_before_retry = await self._repo.get(run_id)
        child_before_retry = self._find_task(run_before_retry, child_task_id)
        await handle_retry_fan_out_child(
            RetryFanOutChildCommand(
                run_id=run_id,
                child_task_id=child_task_id,
            ),
            self._store_v2,
            self._session,
        )

        # Pause the run if active so the executor restarts from the right step
        run = await self._repo.get(run_id)
        oversight_state = self._record_fan_out_child_retry(
            run.oversight_state,
            child_before_retry,
        )
        await self._update_parent_oversight_facts(run_id, oversight_state)
        if run.status == RunStatus.ACTIVE:
            queue = self._get_signal_queue()
            await queue.enqueue(run_id, WorkflowSignal.PAUSE, {"reason": "fan_out_child_retry"})

        await commit_with_event_outbox(self._session)
        # Return fresh run state after all changes committed
        return await self._repo.get(run_id)

    async def start_fan_out_parent(self, run_id: str, task_id: str) -> TaskState:
        """Ensure a fan-out parent has an active attempt and FAN_OUT_RUNNING status."""
        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            raise InvalidTransitionError("graph lifecycle", "start fan-out parent")
        task = self._find_task(run, task_id)
        if task.parent_task_id is not None:
            raise InvalidTransitionError(task.status.value, "start_fan_out_parent (parent only)")
        parent_step = next(
            step for step in run.steps if any(item.id == task_id for item in step.tasks)
        )
        routine_config = (
            RoutineConfig.model_validate(run.routine_embedded)
            if run.routine_embedded is not None
            else None
        )
        start_decision = decide_start_fan_out_parent(
            run.status,
            task.status,
            is_fan_out_parent=has_fan_out_parent_role(
                routine_config,
                step_config_id=parent_step.config_id,
                task_config_id=task.config_id,
                parent_task_id=task.parent_task_id,
            ),
        )
        oversight_decision = DelegationDecision(
            kind=start_decision.delegation_kind,
            work_id=task.id,
            reason=start_decision.delegation_reason,
            stable_state=start_decision.delegation_stable_state,
        )
        if not start_decision.accepted:
            oversight_state = self._delegation_recorder.record_decision(
                run.oversight_state, oversight_decision
            )
            await self._update_parent_oversight_facts(run.id, oversight_state)
            await commit_with_event_outbox(self._session)
            raise InvalidTransitionError(
                task.status.value, start_decision.reason or "start fan-out"
            )

        if start_decision.create_attempt:
            await self.start_task(run_id, task_id)
            run = await self._repo.get(run_id)
            task = self._find_task(run, task_id)

        if start_decision.no_op:
            oversight_state = self._delegation_recorder.record_decision(
                run.oversight_state, oversight_decision
            )
            await self._update_parent_oversight_facts(run.id, oversight_state)
            await commit_with_event_outbox(self._session)
            return task

        status_events = await handle_start_fan_out_parent(
            StartFanOutParentCommand(run_id=run_id, task_id=task_id),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted_batch(status_events)
        await commit_with_event_outbox(self._session)
        refreshed = await self._repo.get(run_id)
        oversight_state = self._delegation_recorder.record_decision(
            refreshed.oversight_state, oversight_decision
        )
        await self._update_parent_oversight_facts(refreshed.id, oversight_state)
        await commit_with_event_outbox(self._session)
        return self._find_task(refreshed, task_id)

    async def start_fan_out_child_task(self, run_id: str, task_id: str) -> TaskState:
        """Create a new attempt for a persisted fan-out child task."""
        run = await self._repo.get(run_id)
        task = self._find_task(run, task_id)
        now = self._clock.now()
        task_decision = decide_task_transition(
            task,
            TaskAction.START_BUILDING,
            TaskDecisionContext(
                now=now,
                new_attempt_id=str(uuid4()),
                duplicate_delivery=True,
                fan_out_child_admission=True,
                run_status=run.status,
                run_execution_mode=run.execution_mode,
            ),
        )
        if not task_decision.accepted:
            raise InvalidTransitionError(task.status.value, task_decision.reason or "start child")
        if task_decision.no_op:
            return task_decision.task
        attempt = task_decision.task.attempts[-1]
        attempt.agent_runner_type = run.agent_runner_type
        attempt.agent_model = run.agent_runner_config.get("model")
        attempt.agent_settings = self._sanitize_agent_runner_config(run.agent_runner_config)

        await handle_create_task_attempt(
            CreateTaskAttemptCommand(
                run_id=run_id,
                task_id=task_id,
                attempt_id=attempt.id,
                attempt_num=attempt.attempt_num,
                started_at=attempt.started_at or now,
                runner_type=attempt.agent_runner_type.value if attempt.agent_runner_type else None,
                agent_model=attempt.agent_model,
            ),
            self._store_v2,
            self._session,
        )
        await self._event_emitter.emit_batch(
            [legacy_task_event_from_decision(run_id, task, task_decision, now)]
        )
        await commit_with_event_outbox(self._session)
        return task_decision.task

    async def update_child_task_state(
        self,
        run_id: str,
        task_id: str,
        updates: dict[str, Any],
        *,
        originating_attempt_id: str,
        parent_task_id: str | None = None,
        child_id: str = "",  # Stable fan-out child UUID (child.child_id)
        fan_out_index: int = 0,
        fan_out_output: str | None = None,
        terminal: bool = False,
    ) -> None:
        """Update a child task's state fields (outcome, error, status, auto_verify_results).

        Loads the run, finds the task, applies the updates dict to the task's
        latest attempt and/or the task itself, then persists.

        Supported keys in ``updates``:
        - ``outcome`` (str): set on latest attempt
        - ``error`` (str): set on latest attempt
        - ``completed_at`` (datetime): set on latest attempt
        - ``auto_verify_results`` (list): set on latest attempt
        A terminal request derives its result from the persisted attempt outcome.
        """
        # NOTE: Do NOT load the full run here.  Loading via self._repo.get()
        # pulls all child tasks into the session graph; if two children commit
        # concurrently, the second commit can overwrite the first child's
        # status with stale values.  The attempt update command projects only
        # the target attempt and task status, which avoids this clobber.
        if "status" in updates:
            raise InvalidTransitionError("caller selected status", "fan-out child outcome")
        attempt_result = await self._session.execute(
            select(AttemptModel.attempt_num).where(
                AttemptModel.id == originating_attempt_id,
                AttemptModel.task_id == task_id,
            )
        )
        originating_attempt_num = attempt_result.scalar_one_or_none()
        if originating_attempt_num is None:
            raise TaskNotFoundError("unknown", task_id)
        reserved_attempt = await self._session.execute(
            update(TaskModel)
            .where(
                TaskModel.id == task_id,
                TaskModel.current_attempt == originating_attempt_num,
            )
            .values(version=TaskModel.version + 1)
        )
        if cast(CursorResult[Any], reserved_attempt).rowcount != 1:
            raise SupersededFanOutAttemptError(task_id, originating_attempt_id)
        current_attempt = originating_attempt_num
        completed_at = updates.get("completed_at")
        if isinstance(completed_at, datetime):
            completed_at = completed_at.isoformat()
        await handle_update_latest_attempt(
            UpdateLatestAttemptCommand(
                run_id=run_id,
                task_id=task_id,
                attempt_id=originating_attempt_id,
                error=updates.get("error") if "error" in updates else None,
                outcome=updates.get("outcome") if "outcome" in updates else None,
                completed_at=completed_at if "completed_at" in updates else None,
                auto_verify_results=updates.get("auto_verify_results")
                if "auto_verify_results" in updates
                else None,
            ),
            self._store_v2,
            self._session,
        )

        # Flush child lifecycle events in the same transaction to avoid extra write
        # contention in concurrent fan-out (all DB writes committed atomically below).
        if terminal:
            run = await self._repo.get(run_id)
            if run.execution_mode != "legacy":
                raise InvalidTransitionError("graph lifecycle", "fan-out child outcome")
            task = self._find_task(run, task_id)
            if task.parent_task_id is None or (
                parent_task_id is not None and task.parent_task_id != parent_task_id
            ):
                raise InvalidTransitionError("unmatched parent", "fan-out child outcome")
            stored_outcome = task.attempts[-1].outcome if task.attempts else None
            if stored_outcome == "passed":
                outcome: Literal["passed", "failed"] = "passed"
            elif stored_outcome == "failed":
                outcome = "failed"
            else:
                raise InvalidTransitionError(str(stored_outcome), "fan-out child outcome")
            action = (
                TaskAction.FAN_OUT_CHILD_SUCCEEDED
                if outcome == "passed"
                else TaskAction.FAN_OUT_CHILD_FAILED
            )
            now = self._clock.now()
            decision = decide_task_transition(
                task,
                action,
                TaskDecisionContext(now=now, child_outcome=outcome),
            )
            if not decision.accepted:
                raise InvalidTransitionError(task.status.value, decision.reason or action.value)
            reserved = await self._session.execute(
                update(TaskModel)
                .where(
                    TaskModel.id == task_id,
                    TaskModel.status == task.status.value,
                    TaskModel.current_attempt == task.current_attempt,
                )
                .values(current_attempt=task.current_attempt)
            )
            if cast(CursorResult[Any], reserved).rowcount != 1:
                raise InvalidTransitionError("stale child", action.value)
            event = legacy_task_event_from_decision(
                run_id,
                task,
                decision,
                now,
                attempt_snapshots=[
                    attempt.model_dump(mode="json") for attempt in decision.task.attempts
                ],
            )
            await self._store_v2.append([event])
            self._event_emitter.notify_persisted(event)
            new_status = decision.task.status
        else:
            new_status = None
        if parent_task_id is not None and new_status is not None:
            if new_status == TaskStatus.COMPLETED:
                event = ChildCompleted(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    event_type="child_completed",
                    parent_task_id=parent_task_id,
                    child_task_id=task_id,
                    child_id=child_id,
                    fan_out_index=fan_out_index,
                    attempt_num=current_attempt,
                    fan_out_output=fan_out_output,
                )
                await self._store_v2.append([event])
                self._event_emitter.notify_persisted(event)
            elif new_status == TaskStatus.FAILED:
                event = ChildFailed(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    event_type="child_failed",
                    parent_task_id=parent_task_id,
                    child_task_id=task_id,
                    child_id=child_id,
                    fan_out_index=fan_out_index,
                    attempt_num=current_attempt,
                    error=updates.get("error"),
                )
                await self._store_v2.append([event])
                self._event_emitter.notify_persisted(event)

        await commit_with_event_outbox(self._session)

    async def start_task(
        self,
        run_id: str,
        task_id: str,
        *,
        _commit: bool = True,
        _start_commit: str | None = None,
        _start_commit_prepared: bool = False,
        _graph_admitted: bool = False,
    ) -> TransitionResult:
        """Start building a task (PENDING -> BUILDING)."""
        run = (
            await self._repo.get(run_id)
            if _graph_admitted
            else await self._reserve_and_reload_task_action(
                run_id, LegacyTaskRunAction.START_ATTEMPT
            )
        )
        engine, state, buffer = self._build_engine(run)

        # Capture start commit before the engine transition so it's available for the event
        start_commit: str | None = None
        if run.worktree_path:
            start_commit = (
                _start_commit
                if _start_commit_prepared
                else get_head_commit(Path(run.worktree_path))
            )

        result = engine.start_task(run_id, task_id, start_commit=start_commit)

        # Store start commit on the attempt (also available via the emitted event)
        if result.success and start_commit:
            task = state.get_task(run_id, task_id)
            if task.attempts:
                task.attempts[-1].start_commit = start_commit

        await self._persist(
            state,
            run_id,
            buffer,
            commit=_commit,
            graph_admitted=_graph_admitted,
        )

        # Call env_lifecycle hook if configured and worktree is available
        if (
            self._env_lifecycle is not None
            and result.success
            and run.worktree_path
            and run.env_file_specs
        ):
            worktree_path = Path(run.worktree_path)
            await self._env_lifecycle.on_task_start(
                run_id=run_id,
                task_id=task_id,
                worktree_path=worktree_path,
            )

        return result

    async def execute_script_task(self, run_id: str, task_id: str) -> TransitionResult:
        """Execute a script-only task.

        Runs the shell script from the task config, captures output, and
        completes or fails the task based on the exit code. Script tasks
        skip the verification phase entirely -- the script result IS the
        verification.

        Flow:
        1. Start the task (PENDING -> BUILDING, creates an Attempt)
        2. Resolve template variables in the script string
        3. Run the script via asyncio.create_subprocess_shell in the worktree
        4. If exit 0: mark task COMPLETED (attempt outcome="passed")
        5. If non-zero: mark task FAILED, pause the run
        """
        import logging

        logger = logging.getLogger(__name__)

        run = await self._reserve_and_reload_task_action(run_id, LegacyTaskRunAction.EXECUTE_SCRIPT)

        # Find the TaskConfig from the routine to get the script
        if run.routine_embedded is None:
            raise InvalidTransitionError("no routine", "execute_script_task (requires routine)")

        routine_config = RoutineConfig.model_validate(run.routine_embedded)

        # Find the task state to get config_id
        task_state: TaskState | None = None
        for step in run.steps:
            for task in step.tasks:
                if task.id == task_id:
                    task_state = task
                    break
            if task_state is not None:
                break

        if task_state is None:
            raise TaskNotFoundError(run_id, task_id)

        # Find matching task config
        task_config: TaskConfig | None = None
        for step_cfg in routine_config.steps:
            for tc in step_cfg.tasks:
                if tc.id == task_state.config_id:
                    task_config = tc
                    break
            if task_config is not None:
                break

        if task_config is None or task_config.script is None:
            raise InvalidTransitionError(
                "no script config", "execute_script_task (requires script in task config)"
            )

        # 1. Start the task (creates an Attempt, moves to BUILDING)
        engine, state, buffer = self._build_engine(run)
        start_result = engine.start_task(run_id, task_id)
        if not start_result.success:
            await self._persist(state, run_id, buffer)
            return start_result

        # Tag the attempt as a script execution
        task_in_state = state.get_task(run_id, task_id)
        if task_in_state.attempts:
            attempt = task_in_state.attempts[-1]
            attempt.agent_runner_type = None
            attempt.agent_settings = {**attempt.agent_settings, "execution_kind": "script"}

        await self._persist(state, run_id, buffer)
        executing_attempt = task_in_state.attempts[-1]
        executing_identity = (
            task_in_state.current_attempt,
            executing_attempt.id,
            executing_attempt.start_commit,
            executing_attempt.end_commit,
        )

        # 2. Resolve template variables in the script
        template_vars: dict[str, str] = {k: str(v) for k, v in run.config.items() if v is not None}
        worktree_path = run.worktree_path
        resolved_script = resolve_template(
            task_config.script,
            variables=template_vars,
            worktree_path=worktree_path,
        )

        # 3. Run the script
        logger.info(f"Run {run_id}: executing script task {task_id}: {resolved_script!r}")

        cwd = worktree_path or "."
        try:
            proc = await asyncio.create_subprocess_shell(
                resolved_script,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout_bytes, _ = await proc.communicate()
            output = stdout_bytes.decode("utf-8", errors="replace") if stdout_bytes else ""
            exit_code = proc.returncode or 0
        except Exception as e:
            output = f"Failed to execute script: {e}"
            exit_code = 1

        # Reacquire the writer and revalidate the exact attempt that launched
        # the process. Recovery can replace a BUILDING attempt while the old
        # process is still running; its eventual result must not complete or
        # fail the replacement attempt.
        run = await self._reserve_and_reload_task_action(run_id, LegacyTaskRunAction.EXECUTE_SCRIPT)
        engine, state, buffer = self._build_engine(run)
        task_in_state = state.get_task(run_id, task_id)
        now = self._clock.now()
        task_decision = decide_task_transition(
            task_in_state,
            TaskAction.SCRIPT_SUCCEEDED if exit_code == 0 else TaskAction.SCRIPT_FAILED,
            TaskDecisionContext(
                now=now,
                script_exit_code=exit_code,
                script_output=output,
            ),
        )
        if not task_decision.accepted:
            raise InvalidTransitionError(
                "stale script execution", task_decision.reason or "script result"
            )
        current_attempt = task_in_state.attempts[-1]
        current_identity = (
            task_in_state.current_attempt,
            current_attempt.id,
            current_attempt.start_commit,
            current_attempt.end_commit,
        )
        if current_identity != executing_identity:
            raise InvalidTransitionError("stale script execution", "script result")
        script_step = self._find_step_for_task(run, task_id)
        script_step.tasks = [
            task_decision.task if item.id == task_id else item for item in script_step.tasks
        ]
        state.update_run(run)
        buffer.emit(legacy_task_event_from_decision(run_id, task_in_state, task_decision, now))

        if exit_code == 0:
            from orchestrator.workflow.engine.transitions import (
                StepDecisionContext,
                decide_step_progression,
            )

            # Check step/run completion
            updated_run = state.get_run(run_id)
            # Load routine config if available for condition evaluation
            routine_config = None
            if updated_run.routine_embedded is not None:
                try:
                    routine_config = RoutineConfig.model_validate(updated_run.routine_embedded)
                except Exception:
                    # If routine config can't be loaded, continue without condition evaluation
                    pass

            progression = decide_step_progression(
                updated_run,
                routine_config=routine_config,
                context=StepDecisionContext(
                    now=now,
                    identity_seed=f"{run_id}:{task_id}:script_success:{exit_code}",
                    run_config=updated_run.config,
                    artifact_conditions=await observe_step_artifact_conditions(worktree_path),
                ),
            )
            updated_run = progression.run
            state.update_run(updated_run)
            for event in progression.events:
                buffer.emit(event)
            if progression.run_action is not None:
                updated_run = self._buffer_legacy_run_decision(
                    updated_run,
                    buffer,
                    progression.run_action,
                    reason=progression.run_reason,
                    physical_stop_complete=True,
                )
                state.update_run(updated_run)

            await self._resolve_run_completion_transition(
                updated_run,
                state,
                buffer,
                old_status=updated_run.status,
            )
            try:
                persisted_run = await self._persist(state, run_id, buffer, commit=False)
                terminal_effect_id = None
                if persisted_run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
                    terminal_effect_id = await self._finish_legacy_run_effects(
                        persisted_run, success=persisted_run.status == RunStatus.COMPLETED
                    )
                await self._commit_and_finalize_terminal_effect(
                    persisted_run.id, terminal_effect_id
                )
            except BaseException:
                await self._session.rollback()
                raise

            logger.info(f"Run {run_id}: script task {task_id} completed successfully")
            return TransitionResult(success=True, new_status=TaskStatus.COMPLETED)
        else:
            # Pause the run
            engine.pause_run(run_id, reason="script_failed", error_detail=output)

            await self._persist(state, run_id, buffer)

            logger.warning(f"Run {run_id}: script task {task_id} failed with exit code {exit_code}")
            return TransitionResult(success=True, new_status=TaskStatus.FAILED)

    async def submit_for_verification(
        self,
        run_id: str,
        task_id: str,
        *,
        _worktree_lock_held: bool = False,
    ) -> TransitionResult:
        """Submit task for verification (BUILDING -> VERIFYING).

        Runs task-level auto-verify once before the checklist gate. If must-items
        fail, the transition is blocked and the task stays in BUILDING with
        actionable feedback on the current attempt.

        Raises:
            GateBlockedError: If the checklist gate does not pass.
        """
        run = await self._repo.get(run_id)
        if run.worktree_path and not _worktree_lock_held:

            async def _owned_submit() -> TransitionResult:
                # The path lookup may have waited behind another service
                # instance. End that read transaction so the owned retry sees
                # the preceding owner's durable task state and receipts.
                await self._session.rollback()
                return await self.submit_for_verification(
                    run_id,
                    task_id,
                    _worktree_lock_held=True,
                )

            return await self._worktree_mutations.run(run.worktree_path, _owned_submit)

        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.SUBMIT_FOR_VERIFICATION
        )
        engine, state, buffer = self._build_engine(run)

        task = state.get_task(run_id, task_id)
        duplicate = decide_task_transition(
            task,
            TaskAction.SUBMIT_FOR_VERIFICATION,
            TaskDecisionContext(now=self._clock.now(), duplicate_delivery=True),
        )
        if duplicate.no_op:
            return duplicate.result
        if not duplicate.accepted and not duplicate.blocking_items:
            raise InvalidTransitionError(
                task.status.value,
                duplicate.reason or "submit for verification",
            )
        # --- Pre-gate auto-verify: run auto-verify before the checklist gate ---
        # If task-level auto-verify items all pass, auto-mark OPEN checklist
        # items as DONE so the gate check succeeds. This prevents agents from
        # needing to explicitly call on_checklist_update() when auto-verify
        # already confirms the work was done.
        task = state.get_task(run_id, task_id)
        step_config_id_pre = resolve_step_config_id_for_task(run, task_id)

        auto_verify_config = resolve_auto_verify_config(run, task.config_id, step_config_id_pre)
        if auto_verify_config is not None and self._auto_verify_runner is not None:
            project_path = _resolve_working_path(run)
            if project_path is not None:
                origin_attempt = task.attempts[-1]
                auto_verify_origin = (
                    task.current_attempt,
                    origin_attempt.id,
                    origin_attempt.start_commit,
                    origin_attempt.end_commit,
                )
                # Auto-commit any uncommitted changes before running auto-verify
                if run.worktree_path:
                    await self._run_event_sourced_worktree_commit(
                        run_id=run_id,
                        task_id=task_id,
                        attempt_id=task.attempts[-1].id if task.attempts else None,
                        worktree_path=run.worktree_path,
                        message=f"Auto-commit builder changes for task {task_id}",
                        commit_type="builder_submit",
                        reason="pre_auto_verify",
                        _worktree_lock_held=True,
                    )

                av_results = await run_auto_verify(
                    auto_verify_config,
                    self._auto_verify_runner,
                    project_path,
                    variables=run.config,
                )

                run = await self._reserve_and_reload_task_action(
                    run_id, LegacyTaskRunAction.SUBMIT_FOR_VERIFICATION
                )
                engine, state, buffer = self._build_engine(run)
                task = state.get_task(run_id, task_id)
                fresh_preview = decide_task_transition(
                    task,
                    TaskAction.SUBMIT_FOR_VERIFICATION,
                    TaskDecisionContext(now=self._clock.now(), preview=True),
                )
                if not fresh_preview.accepted and not fresh_preview.blocking_items:
                    raise InvalidTransitionError(
                        "stale auto-verification",
                        fresh_preview.reason or "submit for verification",
                    )
                fresh_attempt = task.attempts[-1]
                fresh_origin = (
                    task.current_attempt,
                    fresh_attempt.id,
                    fresh_attempt.start_commit,
                    fresh_attempt.end_commit,
                )
                if fresh_origin != auto_verify_origin:
                    raise InvalidTransitionError(
                        "stale auto-verification", "submit for verification"
                    )

                # Store results in the current attempt (success or failure).
                if task.attempts:
                    task.attempts[-1].auto_verify_results = [r.model_dump() for r in av_results]

                all_must_passed, failing_must_ids = evaluate_auto_verify(
                    auto_verify_config, av_results
                )

                # Emit exactly one auto-verify event per submit attempt.
                buffer.emit(
                    AutoVerifyCompleted(
                        timestamp=self._clock.now(),
                        run_id=run_id,
                        event_type="auto_verify_completed",
                        task_id=task_id,
                        passed=all_must_passed,
                        failing_must_items=failing_must_ids,
                        results=[r.model_dump() for r in av_results],
                    )
                )

                # Crash detection happens before any phase transition.
                if has_crashes(av_results):
                    crash_lines: list[str] = []
                    for av in av_results:
                        if av.crashed:
                            crash_lines.append(
                                f"- [{av.item_id}] command `{av.cmd}` CRASHED\n"
                                f"  Error: {av.crash_error or '(unknown)'}"
                            )
                    crash_detail = "Validation script(s) crashed during auto-verify:\n" + "\n".join(
                        crash_lines
                    )
                    await self._persist(state, run_id, buffer)
                    await self.trigger_recovery(run_id, task_id, crash_detail)
                    return TransitionResult(
                        success=True,
                        new_status=TaskStatus.RECOVERING,
                        error="Auto-verify script crashed; recovery triggered",
                    )

                if all_must_passed:
                    # Auto-verify confirms work is done — mark OPEN checklist items as DONE
                    # so the checklist gate passes without requiring explicit self-reporting.
                    for item in task.checklist:
                        if item.status == ChecklistStatus.OPEN:
                            item.status = ChecklistStatus.DONE
                else:
                    # must:true items failed — block immediately instead of
                    # falling through to the engine gate.
                    if task.attempts:
                        failing_lines: list[str] = []
                        for av in av_results:
                            if av.item_id not in failing_must_ids:
                                continue
                            output = av.output.strip() if av.output else ""
                            snippet = output if output else "(no command output)"
                            failing_lines.append(
                                f"- [{av.item_id}] command `{av.cmd}` failed "
                                f"(exit {av.exit_code})\n  Output:\n{snippet}"
                            )
                        if failing_lines:
                            task.attempts[-1].verifier_comment = (
                                "Auto-verify failed. Fix the following and resubmit:\n"
                                + "\n".join(failing_lines)
                            )

                    await self._persist(state, run_id, buffer)
                    return TransitionResult(
                        success=True,
                        new_status=TaskStatus.BUILDING,
                        error="Auto-verify must-items failed (pre-gate)",
                    )

        # --- Capture end commit for git tracking (before engine call so it's in the event) ---
        end_commit: str | None = None
        task_pre = state.get_task(run_id, task_id)
        receipt_attempt_identity: tuple[int, str] | None = None
        if run.worktree_path and task_pre.attempts:
            receipt_attempt_identity = (
                task_pre.current_attempt,
                task_pre.attempts[-1].id,
            )
            # Auto-verify observations may already be buffered. Persist them
            # before the Git helper commits its receipt, then treat everything
            # after that commit as a new guarded application attempt.
            await self._persist(state, run_id, buffer, commit=False)
            # Auto-commit any uncommitted changes left by the builder agent.
            # Some CLI agents (e.g. codex) may not commit their work, and the
            # verifier's git checkout of end_commit would destroy those changes.
            end_commit = await self._run_event_sourced_worktree_commit(
                run_id=run_id,
                task_id=task_id,
                attempt_id=task_pre.attempts[-1].id,
                worktree_path=run.worktree_path,
                message=f"Auto-commit builder changes for task {task_id}",
                commit_type="builder_submit",
                reason="submit_for_verification",
                _worktree_lock_held=True,
            )
            run = await self._reserve_and_reload_task_action(
                run_id, LegacyTaskRunAction.SUBMIT_FOR_VERIFICATION
            )
            engine, state, buffer = self._build_engine(run)
            current_task = state.get_task(run_id, task_id)
            current_identity = (
                current_task.current_attempt,
                current_task.attempts[-1].id if current_task.attempts else "",
            )
            if current_identity != receipt_attempt_identity:
                raise InvalidTransitionError("replacement attempt", "attach submission receipt")

        try:
            result = engine.submit_for_verification(
                run_id,
                task_id,
                end_commit=end_commit,
                duplicate_delivery=True,
            )
        except GateBlockedError:
            # Persist state to record the gate evaluation event
            await self._persist(state, run_id, buffer)
            raise

        if not result.success:
            await self._persist(state, run_id, buffer)
            return result

        # Store end commit on the attempt
        task = state.get_task(run_id, task_id)
        if end_commit and task.attempts:
            task.attempts[-1].end_commit = end_commit

        await self._persist(state, run_id, buffer)
        return result

    async def _run_step_auto_verify(
        self, run: Run, step: "StepState"
    ) -> tuple[bool, list[AutoVerifyResult]]:
        """Run step-level auto-verify items for a newly completed step.

        Returns (all_must_passed, results).
        """
        if run.routine_embedded is None or self._auto_verify_runner is None:
            return True, []

        routine_config = RoutineConfig.model_validate(run.routine_embedded)
        step_config = find_step_config(routine_config, step.config_id)
        if step_config is None or not step_config.step_auto_verify:
            return True, []

        # Build an AutoVerifyConfig from the step-level items
        av_config = AutoVerifyConfig(items=step_config.step_auto_verify)
        cwd = _resolve_working_path(run)
        if cwd is None:
            return True, []

        results = await run_auto_verify(
            av_config, self._auto_verify_runner, cwd, variables=run.config
        )
        all_must_passed, _ = evaluate_auto_verify(av_config, results)
        return all_must_passed, results

    async def complete_verification(self, run_id: str, task_id: str) -> TransitionResult:
        """Complete verification phase.

        After verification completes, checks if the run has reached a terminal state
        (COMPLETED or FAILED) and handles worktree cleanup if configured.
        """
        run = await self._repo.get(run_id)
        task = self._find_task(run, task_id)
        duplicate = decide_task_transition(
            task,
            TaskAction.COMPLETE_VERIFICATION,
            TaskDecisionContext(
                now=self._clock.now(),
                duplicate_delivery=True,
                preview=True,
            ),
        )
        if duplicate.no_op and task.status in {TaskStatus.COMPLETED, TaskStatus.FAILED}:
            return duplicate.result
        if not duplicate.accepted:
            raise InvalidTransitionError(
                task.status.value,
                duplicate.reason or "complete verification",
            )

        # Decide from a read snapshot first. Step verification may execute an
        # arbitrary subprocess, so no SQLite writer reservation may span it.
        verification_task = self._find_task(run, task_id)
        verification_attempt = verification_task.attempts[-1]
        verification_identity = (
            verification_task.current_attempt,
            verification_attempt.id,
            verification_attempt.start_commit,
            verification_attempt.end_commit,
        )
        prev_completed_step_ids = {s.config_id for s in run.steps if s.completed}
        engine, state, buffer = self._build_engine(run)
        result = engine.complete_verification(
            run_id,
            task_id,
            duplicate_delivery=True,
            artifact_conditions=await observe_step_artifact_conditions(run.worktree_path),
        )

        updated_run = state.get_run(run_id)
        newly_completed = [
            step
            for step in updated_run.steps
            if step.completed and step.config_id not in prev_completed_step_ids
        ]
        await self._session.rollback()
        step_auto_verify: dict[str, tuple[bool, list[AutoVerifyResult]]] = {}
        if result.success:
            for step in newly_completed:
                step_auto_verify[step.config_id] = await self._run_step_auto_verify(
                    updated_run, step
                )

        # Reacquire after external work, reload every decision input, and
        # recompute the transition. Stale work is rejected before persistence.
        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.COMPLETE_VERIFICATION
        )
        fresh_task = self._find_task(run, task_id)
        fresh_admission = decide_task_transition(
            fresh_task,
            TaskAction.COMPLETE_VERIFICATION,
            TaskDecisionContext(
                now=self._clock.now(),
                duplicate_delivery=True,
                preview=True,
            ),
        )
        if not fresh_admission.accepted:
            raise InvalidTransitionError(
                "stale verification",
                fresh_admission.reason or "complete verification",
            )
        fresh_attempt = fresh_task.attempts[-1]
        fresh_identity = (
            fresh_task.current_attempt,
            fresh_attempt.id,
            fresh_attempt.start_commit,
            fresh_attempt.end_commit,
        )
        if fresh_identity != verification_identity:
            raise InvalidTransitionError("stale verification", "complete verification")
        prev_completed_step_ids = {s.config_id for s in run.steps if s.completed}
        engine, state, buffer = self._build_engine(run)
        result = engine.complete_verification(
            run_id,
            task_id,
            duplicate_delivery=True,
            artifact_conditions=await observe_step_artifact_conditions(run.worktree_path),
        )
        updated_run = state.get_run(run_id)
        old_run_status = updated_run.status
        fresh_newly_completed = [
            step
            for step in updated_run.steps
            if step.completed and step.config_id not in prev_completed_step_ids
        ]
        if {step.config_id for step in fresh_newly_completed} != set(step_auto_verify):
            raise InvalidTransitionError("stale verification", "complete verification")
        if result.success:
            for step in fresh_newly_completed:
                all_passed, _ = step_auto_verify[step.config_id]
                if not all_passed:
                    updated_run = self._buffer_legacy_run_decision(
                        updated_run,
                        buffer,
                        LegacyRunAction.FAIL,
                        reason=f"Step '{step.config_id}' auto-verify failed",
                        physical_stop_complete=True,
                    )
                    state.update_run(updated_run)
                    break

        await self._resolve_run_completion_transition(
            updated_run,
            state,
            buffer,
            old_status=old_run_status,
        )
        updated_run = state.get_run(run_id)

        try:
            await self._persist(state, run_id, buffer, commit=False)
            if (
                self._env_lifecycle is not None
                and result.success
                and result.new_status == TaskStatus.COMPLETED
                and updated_run.worktree_path
                and updated_run.env_file_specs
            ):
                await self._env_lifecycle.on_task_end(
                    run_id=run_id,
                    task_id=task_id,
                    worktree_path=Path(updated_run.worktree_path),
                )
            terminal_effect_id = None
            if updated_run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
                terminal_effect_id = await self._finish_legacy_run_effects(
                    updated_run, success=updated_run.status == RunStatus.COMPLETED
                )
            await self._commit_and_finalize_terminal_effect(updated_run.id, terminal_effect_id)
        except BaseException:
            await self._session.rollback()
            raise

        return result

    # --- Check/apply split methods for synchronous-check + async-signal pattern ---

    async def check_submission(
        self,
        run_id: str,
        task_id: str,
        *,
        _worktree_lock_held: bool = False,
    ) -> TransitionResult:
        """Check submission readiness without transitioning task state.

        Runs auto-verify, auto-marks checklist items, and validates the checklist
        gate.  On success, persists updated checklist and auto-verify results so
        that a subsequent apply_submission call (via signal) can apply the
        BUILDING → VERIFYING transition.

        Returns:
            success=True, new_status=BUILDING  — gate ready; caller should enqueue
                                                 ACTIVITY_COMPLETED signal.
            success=True, new_status=VERIFYING — idempotent; task already VERIFYING.
            success=True, new_status=RECOVERING — crash recovery triggered.
            success=False, new_status=BUILDING — auto-verify must-items failed;
                                                  error details returned to agent.

        Raises:
            InvalidTransitionError: Run is not ACTIVE or STOPPING.
            GateBlockedError: Checklist gate does not pass after auto-verify.
        """
        run = await self._repo.get(run_id)
        if run.worktree_path and not _worktree_lock_held:

            async def _owned_check() -> TransitionResult:
                await self._session.rollback()
                return await self.check_submission(
                    run_id,
                    task_id,
                    _worktree_lock_held=True,
                )

            return await self._worktree_mutations.run(run.worktree_path, _owned_check)

        self._require_task_action_admission(run, LegacyTaskRunAction.CHECK_SUBMISSION)
        _, state, buffer = self._build_engine(run)

        task = state.get_task(run_id, task_id)
        preview = decide_task_transition(
            task,
            TaskAction.SUBMIT_FOR_VERIFICATION,
            TaskDecisionContext(
                now=self._clock.now(),
                duplicate_delivery=True,
                preview=True,
            ),
        )
        if preview.no_op and task.status == TaskStatus.VERIFYING:
            return preview.result
        if not preview.accepted and not preview.blocking_items:
            raise InvalidTransitionError(
                task.status.value,
                preview.reason or "check submission",
            )

        step_config_id_pre = resolve_step_config_id_for_task(run, task_id)

        auto_verify_config = resolve_auto_verify_config(run, task.config_id, step_config_id_pre)
        if auto_verify_config is not None and self._auto_verify_runner is not None:
            project_path = _resolve_working_path(run)
            if project_path is not None:
                origin_attempt = task.attempts[-1]
                auto_verify_origin = (
                    task.current_attempt,
                    origin_attempt.id,
                    origin_attempt.start_commit,
                    origin_attempt.end_commit,
                )
                if run.worktree_path:
                    await self._run_event_sourced_worktree_commit(
                        run_id=run_id,
                        task_id=task_id,
                        attempt_id=task.attempts[-1].id if task.attempts else None,
                        worktree_path=run.worktree_path,
                        message=f"Auto-commit builder changes for task {task_id}",
                        commit_type="builder_submit",
                        reason="check_submission_pre_auto_verify",
                        _worktree_lock_held=True,
                    )

                av_results = await run_auto_verify(
                    auto_verify_config,
                    self._auto_verify_runner,
                    project_path,
                    variables=run.config,
                )

                run = await self._reserve_and_reload_task_action(
                    run_id, LegacyTaskRunAction.CHECK_SUBMISSION
                )
                _, state, buffer = self._build_engine(run)
                task = state.get_task(run_id, task_id)
                fresh_preview = decide_task_transition(
                    task,
                    TaskAction.SUBMIT_FOR_VERIFICATION,
                    TaskDecisionContext(now=self._clock.now(), preview=True),
                )
                if not fresh_preview.accepted and not fresh_preview.blocking_items:
                    raise InvalidTransitionError(
                        "stale auto-verification",
                        fresh_preview.reason or "check submission",
                    )
                fresh_attempt = task.attempts[-1]
                fresh_origin = (
                    task.current_attempt,
                    fresh_attempt.id,
                    fresh_attempt.start_commit,
                    fresh_attempt.end_commit,
                )
                if fresh_origin != auto_verify_origin:
                    raise InvalidTransitionError("stale auto-verification", "check submission")

                if task.attempts:
                    task.attempts[-1].auto_verify_results = [r.model_dump() for r in av_results]

                all_must_passed, failing_must_ids = evaluate_auto_verify(
                    auto_verify_config, av_results
                )

                buffer.emit(
                    AutoVerifyCompleted(
                        timestamp=self._clock.now(),
                        run_id=run_id,
                        event_type="auto_verify_completed",
                        task_id=task_id,
                        passed=all_must_passed,
                        failing_must_items=failing_must_ids,
                        results=[r.model_dump() for r in av_results],
                    )
                )

                if has_crashes(av_results):
                    crash_lines: list[str] = []
                    for av in av_results:
                        if av.crashed:
                            crash_lines.append(
                                f"- [{av.item_id}] command `{av.cmd}` CRASHED\n"
                                f"  Error: {av.crash_error or '(unknown)'}"
                            )
                    crash_detail = "Validation script(s) crashed during auto-verify:\n" + "\n".join(
                        crash_lines
                    )
                    await self._persist(state, run_id, buffer)
                    await self.trigger_recovery(run_id, task_id, crash_detail)
                    return TransitionResult(
                        success=True,
                        new_status=TaskStatus.RECOVERING,
                        error="Auto-verify script crashed; recovery triggered",
                    )

                if all_must_passed:
                    for item in task.checklist:
                        if item.status == ChecklistStatus.OPEN:
                            item.status = ChecklistStatus.DONE
                else:
                    if task.attempts:
                        failing_lines: list[str] = []
                        for av in av_results:
                            if av.item_id not in failing_must_ids:
                                continue
                            output = av.output.strip() if av.output else ""
                            snippet = output if output else "(no command output)"
                            failing_lines.append(
                                f"- [{av.item_id}] command `{av.cmd}` failed "
                                f"(exit {av.exit_code})\n  Output:\n{snippet}"
                            )
                        if failing_lines:
                            task.attempts[-1].verifier_comment = (
                                "Auto-verify failed. Fix the following and resubmit:\n"
                                + "\n".join(failing_lines)
                            )

                    await self._persist(state, run_id, buffer)
                    return TransitionResult(
                        success=False,
                        new_status=TaskStatus.BUILDING,
                        error="Auto-verify must-items failed (pre-gate)",
                    )

        # Re-fetch task after potential auto-mark updates
        task = state.get_task(run_id, task_id)

        preview = decide_task_transition(
            task,
            TaskAction.SUBMIT_FOR_VERIFICATION,
            TaskDecisionContext(now=self._clock.now(), preview=True),
        )
        if preview.blocking_items:
            await self._persist(state, run_id, buffer)
            raise GateBlockedError("checklist", list(preview.blocking_items))
        if not preview.accepted:
            raise InvalidTransitionError(task.status.value, preview.reason or "check submission")

        # Gate passes — persist updated state (auto-verify results, checklist, events)
        await self._persist(state, run_id, buffer)
        return preview.result

    async def apply_submission(
        self,
        run_id: str,
        task_id: str,
        *,
        _worktree_lock_held: bool = False,
    ) -> TransitionResult:
        """Apply BUILDING → VERIFYING transition after a validated ACTIVITY_COMPLETED signal.

        Called by the signal handler.  Assumes check_submission has already
        validated the gate and persisted updated checklist state.

        Raises:
            InvalidTransitionError: Run is not ACTIVE or STOPPING.
        """
        run = await self._repo.get(run_id)
        if run.worktree_path and not _worktree_lock_held:

            async def _owned_apply() -> TransitionResult:
                await self._session.rollback()
                return await self.apply_submission(
                    run_id,
                    task_id,
                    _worktree_lock_held=True,
                )

            return await self._worktree_mutations.run(run.worktree_path, _owned_apply)

        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.APPLY_SUBMISSION
        )
        engine, state, buffer = self._build_engine(run)

        end_commit: str | None = None
        task = state.get_task(run_id, task_id)
        receipt_attempt_identity: tuple[int, str] | None = None
        duplicate = decide_task_transition(
            task,
            TaskAction.SUBMIT_FOR_VERIFICATION,
            TaskDecisionContext(now=self._clock.now(), duplicate_delivery=True),
        )
        if duplicate.no_op:
            return duplicate.result
        if run.worktree_path and task.attempts:
            receipt_attempt_identity = (task.current_attempt, task.attempts[-1].id)
            end_commit = await self._run_event_sourced_worktree_commit(
                run_id=run_id,
                task_id=task_id,
                attempt_id=task.attempts[-1].id,
                worktree_path=run.worktree_path,
                message=f"Auto-commit builder changes for task {task_id}",
                commit_type="builder_submit",
                reason="apply_submission",
                _worktree_lock_held=True,
            )
            run = await self._reserve_and_reload_task_action(
                run_id, LegacyTaskRunAction.APPLY_SUBMISSION
            )
            engine, state, buffer = self._build_engine(run)
            current_task = state.get_task(run_id, task_id)
            current_identity = (
                current_task.current_attempt,
                current_task.attempts[-1].id if current_task.attempts else "",
            )
            if current_identity != receipt_attempt_identity:
                raise InvalidTransitionError("replacement attempt", "attach submission receipt")

        try:
            result = engine.submit_for_verification(
                run_id,
                task_id,
                end_commit=end_commit,
                duplicate_delivery=True,
            )
        except GateBlockedError:
            await self._persist(state, run_id, buffer)
            raise

        if not result.success:
            await self._persist(state, run_id, buffer)
            return result

        task = state.get_task(run_id, task_id)
        if end_commit and task.attempts:
            task.attempts[-1].end_commit = end_commit

        await self._persist(state, run_id, buffer)
        return result

    async def check_verification(self, run_id: str, task_id: str) -> TransitionResult:
        """Validate that verification can be completed; does not change state.

        Called synchronously by the HTTP endpoint before enqueuing
        ACTIVITY_VERIFIED.

        Returns:
            success=True, new_status=VERIFYING   — task ready; enqueue signal.
            success=True, new_status=COMPLETED   — idempotent; already completed.
            success=True, new_status=FAILED      — idempotent; already failed.

        Raises:
            InvalidTransitionError: Run or task is not in a valid state.
            TaskNotFoundError: Task not found in the run.
        """
        run = await self._repo.get(run_id)
        task = self._find_task(run, task_id)
        preview = decide_task_transition(
            task,
            TaskAction.COMPLETE_VERIFICATION,
            TaskDecisionContext(
                now=self._clock.now(),
                duplicate_delivery=True,
                preview=True,
            ),
        )
        if (
            preview.accepted
            and preview.no_op
            and task.status
            in {
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
            }
        ):
            return preview.result

        self._require_task_action_admission(run, LegacyTaskRunAction.CHECK_VERIFICATION)
        if not preview.accepted:
            raise InvalidTransitionError(task.status.value, preview.reason or "check verification")
        return preview.result

    async def apply_verification(self, run_id: str, task_id: str) -> TransitionResult:
        """Apply verification outcome after a validated ACTIVITY_VERIFIED signal.

        Called by the signal handler.  Delegates to complete_verification which
        evaluates grades and applies the VERIFYING → outcome transition plus all
        post-transition side effects (step auto-verify, env_lifecycle, worktree
        cleanup).
        """
        return await self.complete_verification(run_id, task_id)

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

    def _drop_stale_final_validation(
        self,
        parent: Run,
        oversight_state: dict[str, Any],
    ) -> dict[str, Any]:
        _ = parent
        return oversight_state

    def _fan_out_children_for_parent(
        self,
        run: Run,
        parent_task_id: str,
    ) -> list[TaskState]:
        return [
            task
            for step in run.steps
            for task in step.tasks
            if task.parent_task_id == parent_task_id
        ]

    def _fan_out_command_key(self, parent_task_id: str, child_task_id: str, action: str) -> str:
        return f"{parent_task_id}:{child_task_id}:fan-out:{action}"

    def _record_fan_out_child_launches(
        self,
        owner_state: dict[str, Any],
        children: list[TaskState],
    ) -> dict[str, Any]:
        state = dict(owner_state)
        for child in children:
            work = work_from_fan_out_child(child)
            state, _, _ = self._delegation_recorder.apply_command(
                state,
                work,
                DelegateCommand(
                    kind="launch",
                    work_id=child.id,
                    owner_id=work.owner_id,
                    idempotency_key=self._fan_out_command_key(
                        work.owner_id,
                        child.id,
                        "launch",
                    ),
                    expected_generation=work.generation,
                ),
            )
        return state

    def _record_fan_out_child_retry(
        self,
        owner_state: dict[str, Any],
        child: TaskState,
    ) -> dict[str, Any]:
        work = work_from_fan_out_child(child)
        if work.status == "requested":
            work = work.model_copy(update={"status": "review"})
        state, _, _ = self._delegation_recorder.apply_command(
            owner_state,
            work,
            DelegateCommand(
                kind="retry",
                work_id=child.id,
                owner_id=work.owner_id,
                idempotency_key=self._fan_out_command_key(
                    work.owner_id,
                    child.id,
                    f"retry:{work.generation}",
                ),
                expected_generation=work.generation,
            ),
        )
        return state

    def _record_delegate_result_once(
        self,
        owner_state: dict[str, Any],
        result: DelegateResultEnvelope,
        decision: DelegationDecision,
    ) -> dict[str, Any]:
        for item in self._state_dict_list(owner_state.get("delegation_results")):
            if (
                item.get("work_id") == result.work_id
                and item.get("generation") == result.generation
            ):
                return owner_state
        return self._delegation_recorder.record_result(
            owner_state,
            result,
            decision,
        )

    def _fan_out_work_for_command(
        self,
        owner_state: dict[str, Any],
        child: TaskState,
    ) -> DelegatedWork:
        """Build live fan-out work while preserving durable command fences."""
        work = work_from_fan_out_child(child)
        raw_work = owner_state.get("delegated_work")
        if isinstance(raw_work, dict):
            delegated_work = cast(dict[str, Any], raw_work)
            raw_child_work = delegated_work.get(child.id)
            if isinstance(raw_child_work, dict):
                existing = DelegatedWork.model_validate(raw_child_work)
                work = work.model_copy(
                    update={
                        "idempotency_keys": existing.idempotency_keys,
                        "owner_token": existing.owner_token,
                    }
                )
        return work

    def _record_fan_out_child_terminal_result(
        self,
        owner_state: dict[str, Any],
        child: TaskState,
    ) -> dict[str, Any]:
        if child.status not in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            return owner_state
        work = self._fan_out_work_for_command(owner_state, child)
        passed = child.status == TaskStatus.COMPLETED
        command_kind: Literal["integrate", "reject"] = "integrate" if passed else "reject"
        state, _, decision = self._delegation_recorder.apply_command(
            owner_state,
            work,
            DelegateCommand(
                kind=command_kind,
                work_id=child.id,
                owner_id=work.owner_id,
                idempotency_key=self._fan_out_command_key(
                    work.owner_id,
                    child.id,
                    f"{command_kind}:{work.generation}",
                ),
                expected_generation=work.generation,
            ),
        )
        if decision.kind == "stale_command_ignored":
            return state
        return self._record_delegate_result_once(
            state,
            DelegateResultEnvelope(
                work_id=child.id,
                generation=work.generation,
                terminal_status="completed" if passed else "failed",
                outcome="fan_out_child_completed" if passed else "fan_out_child_failed",
                validation_status="valid",
                integration_ready=passed,
                reasons=() if passed else ("fan_out_child_failed",),
            ),
            DelegationDecision(
                kind="complete" if passed else "reject",
                work_id=child.id,
                reason="fan_out_child_completed" if passed else "fan_out_child_failed",
                stable_state=None if passed else "NeedsRevision",
            ),
        )

    def _task_state_from_model(self, task_model: Any) -> TaskState:
        return TaskState(
            id=task_model.id,
            config_id=task_model.config_id,
            title=task_model.title,
            status=TaskStatus(task_model.status),
            current_attempt=task_model.current_attempt,
            parent_task_id=task_model.parent_task_id,
            fan_out_index=task_model.fan_out_index,
            fan_out_input=task_model.fan_out_input,
            fan_out_output=task_model.fan_out_output,
            child_id=task_model.child_id,
        )

    def _resolved_child_run_ids(self, parent: Run) -> set[str]:
        """Return historical resolved child IDs from stored legacy facts."""
        state = parent.oversight_state
        values: set[str] = set()
        for key in ("accepted_child_run_ids", "rejected_child_run_ids", "abandoned_child_run_ids"):
            raw = state.get(key)
            if isinstance(raw, list):
                values.update(item for item in cast(list[Any], raw) if isinstance(item, str))
        return values

    def _max_child_runs_for_parent(self, parent: Run) -> int:
        """Legacy child-run creation is retired."""
        _ = parent
        return 0

    def _state_dict_list(self, value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        return [
            cast(dict[str, Any], item) for item in cast(list[Any], value) if isinstance(item, dict)
        ]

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

    async def update_checklist_item(
        self,
        run_id: str,
        task_id: str,
        req_id: str,
        status: ChecklistStatus,
        note: str | None = None,
    ) -> ChecklistItem:
        """Update a checklist item status."""
        run = await self._repo.get(run_id)
        if run.status != RunStatus.ACTIVE:
            raise InvalidTransitionError(
                run.status.value, "update_checklist_item (requires ACTIVE run)"
            )
        state = SessionStateManager()
        state.add_run(run)
        task = state.get_task(run_id, task_id)

        # B15: Reject updates on completed/failed tasks and during verification
        if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.VERIFYING):
            raise InvalidTransitionError(
                task.status.value, "update_checklist_item (task is terminal or in verification)"
            )

        resolved_req_id = self._resolve_req_id(run_id, task, req_id)
        await handle_update_checklist_item(
            UpdateChecklistItemCommand(
                run_id=run_id,
                task_id=task_id,
                req_id=resolved_req_id,
                status=status,
                note=note,
            ),
            self._store_v2,
            self._session,
        )
        await commit_with_event_outbox(self._session)
        reloaded = await self._repo.get(run_id)
        updated_task = self._find_task(reloaded, task_id)
        for item in updated_task.checklist:
            if item.req_id == resolved_req_id:
                return item
        raise ChecklistItemNotFoundError(run_id, task_id, resolved_req_id)

    async def escalate_requirement(
        self,
        run_id: str,
        task_id: str,
        req_id: str,
        reason: str,
    ) -> Run:
        """Flag a requirement as unfulfillable and pause the run."""
        run = await self._repo.get(run_id)
        engine, state, buffer = self._build_engine(run)
        task = state.get_task(run_id, task_id)
        resolved_req_id = self._resolve_req_id(run_id, task, req_id)
        engine.escalate_requirement(run_id, task_id, resolved_req_id, reason)
        return await self._persist(state, run_id, buffer)

    async def set_grade(
        self,
        run_id: str,
        task_id: str,
        req_id: str,
        grade: str,
        grade_reason: str | None = None,
    ) -> ChecklistItem:
        """Set a grade on a checklist item."""
        run = await self._repo.get(run_id)
        if run.status != RunStatus.ACTIVE:
            raise InvalidTransitionError(run.status.value, "set_grade (requires ACTIVE run)")
        state = SessionStateManager()
        state.add_run(run)
        task = state.get_task(run_id, task_id)

        from orchestrator.state.errors import ChecklistItemNotFoundError

        # B5+B15: Only allow grading during VERIFYING phase.
        # Also tolerate terminal states (FAILED/COMPLETED) so that agents
        # can finish recording grades even after complete_verification has
        # already transitioned the task (e.g. parallel tool calls).
        if task.status not in (
            TaskStatus.VERIFYING,
            TaskStatus.FAILED,
            TaskStatus.COMPLETED,
        ):
            raise InvalidTransitionError(
                task.status.value, "set_grade (only allowed in VERIFYING or terminal status)"
            )

        # B16: Validate grade against routine's configured grade_scale
        if run.routine_embedded is not None:
            routine_config = RoutineConfig.model_validate(run.routine_embedded)
            # Find which step contains this task to resolve config correctly
            step_config_id = None
            for step in run.steps:
                for t in step.tasks:
                    if t.id == task_id:
                        step_config_id = step.config_id
                        break
                if step_config_id is not None:
                    break

            task_config = find_task_config(routine_config, task.config_id, step_config_id)
            if task_config is not None:
                grade_scale = task_config.verifier.submission_template.grade_scale
                if grade not in grade_scale:
                    raise ValueError(
                        f"Invalid grade '{grade}'. Must be one of: {', '.join(grade_scale)}"
                    )

        resolved_req_id = self._resolve_req_id(run_id, task, req_id)

        if not any(item.req_id == resolved_req_id for item in task.checklist):
            raise ChecklistItemNotFoundError(run_id, task_id, req_id)

        await handle_set_checklist_grade(
            SetChecklistGradeCommand(
                run_id=run_id,
                task_id=task_id,
                req_id=resolved_req_id,
                grade=grade,
                grade_reason=grade_reason,
            ),
            self._store_v2,
            self._session,
        )
        await commit_with_event_outbox(self._session)
        reloaded = await self._repo.get(run_id)
        updated_task = self._find_task(reloaded, task_id)
        for item in updated_task.checklist:
            if item.req_id == resolved_req_id:
                return item
        raise ChecklistItemNotFoundError(run_id, task_id, resolved_req_id)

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

    @staticmethod
    def _parse_numeric_req_id(value: str) -> int | None:
        """Parse flexible numeric requirement IDs.

        Accepts forms like ``1``, ``01``, ``R1``, ``r1``, ``R-01``, ``r_001``.
        Returns the numeric portion as int, or None if the value is non-numeric.
        """
        match = re.fullmatch(r"(?i)r?[-_\s]*0*(\d+)", value.strip())
        if match is None:
            return None
        return int(match.group(1))

    def _resolve_req_id(self, run_id: str, task: TaskState, req_id: str) -> str:
        """Resolve flexible req_id inputs to the canonical checklist req_id.

        Resolution order:
        1. Exact match.
        2. Case-insensitive exact match (if unique).
        3. Numeric normalization (e.g. R-01 -> R1, 1 -> R1) if unique.
        """
        from orchestrator.state.errors import ChecklistItemNotFoundError

        # 1) Exact match
        for item in task.checklist:
            if item.req_id == req_id:
                return item.req_id

        # 2) Case-insensitive exact
        lowered = req_id.lower()
        case_matches = [item.req_id for item in task.checklist if item.req_id.lower() == lowered]
        if len(case_matches) == 1:
            return case_matches[0]

        # 3) Numeric normalization
        target_num = self._parse_numeric_req_id(req_id)
        if target_num is not None:
            numeric_matches = [
                item.req_id
                for item in task.checklist
                if self._parse_numeric_req_id(item.req_id) == target_num
            ]
            if len(numeric_matches) == 1:
                return numeric_matches[0]

        raise ChecklistItemNotFoundError(run_id, task.id, req_id)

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

    # --- Human interaction methods ---

    async def request_clarification(
        self,
        run_id: str,
        task_id: str,
        questions: list[ClarificationQuestion],
        *,
        pause_run: bool = False,
        _commit: bool = True,
        _graph_admitted: bool = False,
    ) -> ClarificationRequest:
        """Request clarification from human.

        Transitions task to PENDING_USER_ACTION and creates ClarificationRequest.
        Emits ClarificationRequested event.
        """
        import uuid

        validate_clarification_questions(questions)

        run = await self._repo.get(run_id)
        task = self._find_task(run, task_id)
        if not _graph_admitted:
            self._require_task_action_admission(run, LegacyTaskRunAction.REQUEST_CLARIFICATION)

        # Create clarification request
        request = ClarificationRequest(
            id=str(uuid.uuid4()),
            run_id=run_id,
            task_id=task_id,
            attempt_num=task.current_attempt,
            questions=questions,
            created_at=self._clock.now(),
        )

        events = await handle_record_clarification_request(
            RecordClarificationRequestCommand(
                run_id=run_id,
                task_id=task_id,
                request_id=request.id,
                questions=[q.model_dump(mode="json") for q in questions],
                requested_at=request.created_at,
                execution_mode=run.execution_mode,
            ),
            self._store_v2,
            self._session,
        )

        self._event_emitter.notify_persisted(events[0])
        if pause_run:
            await self._get_signal_queue().enqueue(
                run_id,
                WorkflowSignal.PAUSE,
                {
                    "reason": "awaiting_user_input",
                    "clarification_request_id": request.id,
                },
            )
        if _commit:
            await commit_with_event_outbox(self._session)

        return request

    async def respond_to_clarification(
        self,
        run_id: str,
        task_id: str,
        request_id: str,
        answers: list[ClarificationAnswer],
        responded_by: str,
        *,
        skipped: bool = False,
        skip_reason: str | None = None,
    ) -> TransitionResult:
        """Submit answers to clarification request.

        Writes to artifact file, transitions task back to BUILDING.
        Emits ClarificationResponded event.
        """
        from sqlalchemy import func, select as sa_select

        from orchestrator.db import ClarificationRequestModel

        run = await self._repo.get(run_id)
        task = self._find_task(run, task_id)
        if not _is_graph_run(run):
            self._require_task_action_admission(run, LegacyTaskRunAction.RESPOND_CLARIFICATION)

        # Get the request
        request = await self._repo.get_clarification_request(request_id)
        if request is None:
            raise RunNotFoundError(f"Clarification request {request_id} not found")
        if request.run_id != run_id or request.task_id != task_id:
            raise ClarificationConflictError(
                f"Clarification request {request_id} does not belong to run {run_id} task {task_id}"
            )
        if request.responded_at is not None:
            raise ClarificationConflictError(
                f"Clarification request {request_id} has already been answered"
            )
        if task.pending_clarification_id != request_id:
            raise ClarificationConflictError(
                f"Clarification request {request_id} is not the task's current pending request"
            )
        if (
            task.status != TaskStatus.PENDING_USER_ACTION
            or task.pending_action_type != "clarification"
        ):
            raise ClarificationConflictError(
                f"Clarification request {request_id} is stale because the task is no longer "
                "awaiting clarification"
            )
        now = self._clock.now()
        if skipped:
            if skip_reason is None or not skip_reason.strip():
                raise ClarificationValidationError(
                    "A skipped clarification requires a non-empty skip reason"
                )
            if any(not answer.skipped for answer in answers):
                raise ClarificationValidationError(
                    "A skipped clarification cannot also contain answered questions"
                )
            answered_ids = [answer.question_id for answer in answers]
            if len(set(answered_ids)) != len(answered_ids):
                raise ClarificationValidationError(
                    "A skipped clarification contains duplicate question answers"
                )
            known_ids = {question.id for question in request.questions}
            unknown_ids = set(answered_ids) - known_ids
            if unknown_ids:
                raise ClarificationValidationError(
                    "A skipped clarification references unknown question(s): "
                    + ", ".join(sorted(unknown_ids))
                )
            answers_by_id = {answer.question_id: answer for answer in answers}
            answers = [
                answers_by_id[question.id].model_copy(update={"skip_reason": skip_reason})
                if question.id in answers_by_id
                else ClarificationAnswer(
                    question_id=question.id,
                    answered_by=responded_by,
                    answered_at=now,
                    skipped=True,
                    skip_reason=skip_reason,
                )
                for question in request.questions
            ]
        elif skip_reason is not None:
            raise ClarificationValidationError(
                "skip_reason is only valid when the clarification is skipped"
            )
        validate_clarification_answers(request.questions, answers)

        # Create response
        response = ClarificationResponse(
            request_id=request_id,
            answers=answers,
            responded_at=now,
        )

        # --- Write clarification Q&A to artifact file ---
        # Determine artifact path from routine config
        artifact_path: Path | None = None
        if run.routine_embedded is not None and run.worktree_path:
            routine_config = RoutineConfig.model_validate(run.routine_embedded)
            clarifications_config = routine_config.clarifications
            if clarifications_config is not None:
                artifact_path = resolve_worktree_artifact_path(
                    Path(run.worktree_path),
                    clarifications_config.artifact_path,
                    run.config,
                )

        clarification_line_range: tuple[str, int, int] | None = None

        # Determine skipped questions
        skipped_question_texts: list[str] | None = None
        skipped_prompt_reason: str | None = None
        skipped_ids = {a.question_id for a in answers if a.skipped}
        if skipped_ids:
            skipped_question_texts = [q.question for q in request.questions if q.id in skipped_ids]
            for a in answers:
                if a.skipped and a.skip_reason:
                    skipped_prompt_reason = a.skip_reason
                    break

        # Transition back to building only from the durable pending state that
        # owns this request. Stale markers on tasks that already advanced must
        # not accept a late answer or mutate task state.
        task_decision = decide_task_transition(
            task,
            TaskAction.RESUME_CLARIFICATION,
            TaskDecisionContext(now=now),
        )
        if not task_decision.accepted:
            raise InvalidTransitionError(task.status.value, task_decision.reason or "clarification")
        task = task_decision.task
        result = task_decision.result

        # Compress Q&A into compact decisions (pure function, always available).
        # Raw Q&A is archived in the artifact file; decisions are the compact form
        # passed downstream to prompt assembly and persisted as a run config delta.
        compressed: CompressedDecisions = compress_clarifications(request, response)
        run_config_delta: dict[str, Any] = {}
        if compressed.decisions:
            serialized_decisions = [
                {
                    "question": decision.question,
                    "decision": decision.decision,
                    "rationale": decision.rationale,
                }
                for decision in compressed.decisions
            ]
            raw_scoped: object = run.config.get("_compressed_decisions_by_task")
            scoped: dict[str, Any] = (
                {str(key): value for key, value in cast(dict[object, object], raw_scoped).items()}
                if isinstance(raw_scoped, dict)
                else {}
            )
            if not scoped:
                legacy_decisions: object = run.config.get("_compressed_decisions")
                legacy_request_id: object = run.config.get("_compressed_decisions_request_id")
                if isinstance(legacy_decisions, list) and isinstance(legacy_request_id, str):
                    legacy_request = await self._repo.get_clarification_request(legacy_request_id)
                    if legacy_request is not None:
                        scoped[legacy_request.task_id] = {
                            "request_ids": [legacy_request_id],
                            "decisions": list(cast(list[object], legacy_decisions)),
                        }
            raw_task_entry: object = scoped.get(task_id)
            task_entry: dict[object, object] = (
                cast(dict[object, object], raw_task_entry)
                if isinstance(raw_task_entry, dict)
                else {}
            )
            raw_existing_decisions: object = task_entry.get("decisions")
            existing_decisions: list[object] = (
                list(cast(list[object], raw_existing_decisions))
                if isinstance(raw_existing_decisions, list)
                else []
            )
            raw_request_ids: object = task_entry.get("request_ids")
            request_ids: list[object] = (
                list(cast(list[object], raw_request_ids))
                if isinstance(raw_request_ids, list)
                else []
            )
            existing_decisions.extend(serialized_decisions)
            request_ids.append(compressed.source_request_id)
            scoped[task_id] = {
                "request_ids": request_ids,
                "decisions": existing_decisions,
            }
            run_config_delta = {
                # This event owns only one task's entry. The run projector
                # merges entries so concurrent responses for different tasks
                # cannot overwrite one another with stale whole-map snapshots.
                "_compressed_decisions_by_task": {
                    legacy_task_id: legacy_entry
                    for legacy_task_id, legacy_entry in scoped.items()
                    if legacy_task_id == task_id or not isinstance(raw_scoped, dict)
                },
                # Continue writing the historical mirror for old readers. New
                # readers prefer the task-scoped collection above.
                "_compressed_decisions": serialized_decisions,
                "_compressed_decisions_request_id": compressed.source_request_id,
            }

        events = await handle_record_clarification_response(
            RecordClarificationResponseCommand(
                run_id=run_id,
                task_id=task_id,
                request_id=request_id,
                response_id=str(uuid4()),
                answers=[answer.model_dump(mode="json") for answer in answers],
                responded_by=responded_by,
                responded_at=now,
                run_config_delta=run_config_delta,
                execution_mode=run.execution_mode,
            ),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted(events[0])

        # The durable conditional claim above decides the sole winner before
        # any process-external artifact mutation. The artifact is written before
        # commit so an I/O failure can roll back the claim and event. A stable
        # marker makes retry idempotent if a later database commit fails.
        if artifact_path is not None:
            try:
                step_id = self._find_step_for_task(run, task_id).id
                count_result = await self._session.execute(
                    sa_select(func.count())
                    .select_from(ClarificationRequestModel)
                    .where(
                        ClarificationRequestModel.run_id == run_id,
                        ClarificationRequestModel.task_id == task_id,
                    )
                )
                clarification_number = count_result.scalar_one()
                artifact_path.parent.mkdir(parents=True, exist_ok=True)
                existing_text = artifact_path.read_text() if artifact_path.exists() else ""
                marker = f"<!-- clarification-request:{request.id} -->"
                if marker in existing_text:
                    lines = existing_text.splitlines()
                    start_line = lines.index(marker) + 1
                    end_line = len(lines)
                    for index, line in enumerate(lines[start_line:], start=start_line + 1):
                        if line.startswith("<!-- clarification-request:"):
                            end_line = index - 1
                            break
                else:
                    text, _, section_line_count = format_clarification_artifact(
                        request, response, step_id, clarification_number
                    )
                    current_line_count = len(existing_text.splitlines())
                    if not existing_text:
                        header = build_artifact_header()
                        artifact_path.write_text(header)
                        current_line_count = len(header.splitlines())
                    with open(artifact_path, "a") as artifact_file:
                        artifact_file.write(text)
                        if not text.endswith("\n"):
                            artifact_file.write("\n")
                    start_line = current_line_count + 1
                    end_line = current_line_count + section_line_count
                clarification_line_range = (str(artifact_path), start_line, end_line)
            except OSError:
                await rollback_with_event_outbox(self._session)
                raise

        await commit_with_event_outbox(self._session)

        # Build builder prompt with clarification context for downstream use
        task_config_obj: TaskConfig | None = None
        step_context_str: str | None = None
        if run.routine_embedded is not None:
            routine_config = RoutineConfig.model_validate(run.routine_embedded)
            for step in routine_config.steps:
                for tc in step.tasks:
                    if tc.id == task.config_id:
                        task_config_obj = tc
                        step_context_str = step.step_context
                        break
                if task_config_obj is not None:
                    break

        if task_config_obj is not None:
            clarifications_path: str | None = (
                str(artifact_path) if artifact_path is not None else None
            )
            prompt_config = dict(run.config)
            prompt_config.update(run_config_delta)
            accumulated_decisions = decisions_from_config(prompt_config, task_id=task_id)
            generate_builder_prompt(
                task_config_obj,
                task,
                prompt_config,
                step_context=step_context_str,
                clarifications_path=clarifications_path,
                clarification_line_range=clarification_line_range,
                skipped_questions=skipped_question_texts,
                skip_reason=skipped_prompt_reason,
                decisions=accumulated_decisions,
            )

        return result

    async def enqueue_clarification_resume(
        self, run_id: str, clarification_request_id: str | None = None
    ) -> bool:
        """Queue resume after an accepted answer, including before PAUSE is consumed."""

        run = await self._repo.get(run_id)
        if _is_graph_run(run):
            from orchestrator.graph import (
                GraphContinuationIdentity,
                decide_graph_continuation_request,
            )
            from orchestrator.graph_runtime import read_graph_continuation_facts

            if clarification_request_id is None:
                clarification_request_id = await self._session.scalar(
                    select(ClarificationRequestModel.id)
                    .where(
                        ClarificationRequestModel.run_id == run_id,
                        ClarificationRequestModel.responded_at.is_not(None),
                    )
                    .order_by(ClarificationRequestModel.responded_at.desc())
                    .limit(1)
                )
            if not clarification_request_id:
                return False
            facts = await read_graph_continuation_facts(
                self._session,
                run_id,
                clarification_request_id=clarification_request_id,
            )
            decision = decide_graph_continuation_request(
                facts,
                GraphContinuationIdentity(
                    source="clarification_response",
                    request_id=clarification_request_id,
                ),
            )
            if decision.disposition == "reject":
                return False
            await self._get_signal_queue().enqueue(
                run_id,
                WorkflowSignal.RESUME,
                {
                    "source": "clarification_response",
                    "clarification_request_id": clarification_request_id,
                    "clarification_pause_position": decision.expected_pause_position,
                    "clarification_pause_obligation_id": (decision.identity.pause_obligation_id),
                    "expected_pause_reason": decision.expected_pause_reason,
                },
            )
            await commit_with_event_outbox(self._session)
            return True
        if not decide_legacy_clarification_continuation(self._legacy_run_facts(run)).accepted:
            return False
        await self._get_signal_queue().enqueue(
            run_id,
            WorkflowSignal.RESUME,
            {"source": "clarification_response"},
        )
        await commit_with_event_outbox(self._session)
        return True

    async def has_pending_clarification_lifecycle(self, run_id: str) -> bool:
        """Whether clarification owns the run's next lifecycle transition.

        The pending-action check covers the ordinary waiting state. Inspecting
        the durable signal queue also covers a fast answer that clears the
        action before the queued PAUSE and RESUME have been consumed.
        """

        actions = await self.get_pending_actions(run_id)
        if any(action.get("action_type") == "clarification" for action in actions):
            return True
        signals = await self._get_signal_queue().pending(run_id)
        return any(
            signal.signal_type == WorkflowSignal.PAUSE
            and (signal.payload or {}).get("reason") == "awaiting_user_input"
            for signal in signals
        )

    async def get_pending_clarification(
        self,
        run_id: str,
        task_id: str,
    ) -> ClarificationRequest | None:
        """Get pending clarification request for a task."""
        return await self._repo.get_pending_clarification(run_id, task_id)

    async def get_clarification_history(
        self,
        run_id: str,
        task_id: str,
    ) -> list[tuple[ClarificationRequest, ClarificationResponse | None]]:
        """Get all clarification rounds for a task in ascending creation order."""
        return await self._repo.get_clarification_history(run_id, task_id)

    async def approve_task(
        self,
        run_id: str,
        task_id: str,
        approved_by: str,
        comment: str | None = None,
    ) -> TransitionResult:
        """Approve a task awaiting human approval.

        Transitions task to COMPLETED.
        Emits ApprovalDecision event.
        """
        run = await self._repo.get(run_id)
        step = self._find_step_for_task(run, task_id)

        now = self._clock.now()
        events = await handle_record_approval_decision(
            RecordApprovalDecisionCommand(
                run_id=run_id,
                task_id=task_id,
                step_id=step.id,
                approved=True,
                comment=comment,
                decided_by=approved_by,
                decided_at=now,
            ),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted(events[0])

        await commit_with_event_outbox(self._session)

        assert isinstance(events[0].new_status, TaskStatus)
        return TransitionResult(success=True, new_status=events[0].new_status)

    async def reject_task(
        self,
        run_id: str,
        task_id: str,
        rejected_by: str,
        reason: str | None = None,
    ) -> TransitionResult:
        """Reject a task awaiting human approval.

        Transitions task back to BUILDING for revision.
        Emits ApprovalDecision event.
        """
        run = await self._repo.get(run_id)
        step = self._find_step_for_task(run, task_id)

        now = self._clock.now()
        events = await handle_record_approval_decision(
            RecordApprovalDecisionCommand(
                run_id=run_id,
                task_id=task_id,
                step_id=step.id,
                approved=False,
                comment=reason,
                decided_by=rejected_by,
                decided_at=now,
                new_attempt_id=str(uuid4()),
            ),
            self._store_v2,
            self._session,
        )
        self._event_emitter.notify_persisted(events[0])

        await commit_with_event_outbox(self._session)

        assert isinstance(events[0].new_status, TaskStatus)
        return TransitionResult(success=True, new_status=events[0].new_status)

    async def force_accept_task(
        self,
        run_id: str,
        task_id: str,
        accepted_by: str,
        comment: str | None = None,
    ) -> TransitionResult:
        """Override verification failure and force-complete a task.

        Works from FAILED, BUILDING, or VERIFYING states.
        Bypasses grade evaluation and marks the task COMPLETED.
        Handles step/run completion cascade via the engine.
        Emits ApprovalDecision event with override flag in comment.
        """
        run = await self._reserve_and_reload_task_action(run_id, LegacyTaskRunAction.FORCE_ACCEPT)
        task = self._find_task(run, task_id)
        step = self._find_step_for_task(run, task_id)
        old_status = task.status
        old_run_status = run.status

        engine, state, buffer = self._build_engine(run)
        result = engine.force_accept(
            run_id,
            task_id,
            artifact_conditions=await observe_step_artifact_conditions(run.worktree_path),
        )
        if not result.success:
            raise InvalidTransitionError(old_status.value, result.new_status.value)

        updated_run = state.get_run(run_id)
        await self._resolve_run_completion_transition(
            updated_run,
            state,
            buffer,
            old_status=old_run_status,
        )
        updated_run = state.get_run(run_id)
        await self._persist(state, run_id, buffer, commit=False)

        override_comment = f"[force-accepted by {accepted_by}]"
        if comment:
            override_comment += f" {comment}"
        await self._event_emitter.emit(
            ApprovalDecision(
                timestamp=self._clock.now(),
                run_id=run_id,
                event_type="approval_decision",
                task_id=task_id,
                step_id=step.id,
                approved=True,
                comment=override_comment,
                decided_by=accepted_by,
            )
        )

        try:
            if (
                self._env_lifecycle is not None
                and updated_run.worktree_path
                and updated_run.env_file_specs
            ):
                await self._env_lifecycle.on_task_end(
                    run_id=run_id,
                    task_id=task_id,
                    worktree_path=Path(updated_run.worktree_path),
                )
            terminal_effect_id = None
            if updated_run.status in (RunStatus.COMPLETED, RunStatus.FAILED):
                terminal_effect_id = await self._finish_legacy_run_effects(
                    updated_run, success=updated_run.status == RunStatus.COMPLETED
                )
            await self._commit_and_finalize_terminal_effect(updated_run.id, terminal_effect_id)
        except BaseException:
            await self._session.rollback()
            raise

        return result

    async def get_pending_actions(
        self,
        run_id: str,
    ) -> list[dict[str, Any]]:
        """Get all pending user actions for a run."""
        run = await self._repo.get(run_id)

        if _is_graph_run(run):
            # Graph clarifications are mapped to durable runtime task IDs.
            # Their pending requests, rather than legacy current_step_index
            # or workflow-row lifecycle, decide what the operator can answer.
            rows = await self._session.execute(
                select(ClarificationRequestModel.task_id, TaskModel.step_id)
                .join(TaskModel, TaskModel.id == ClarificationRequestModel.task_id)
                .where(
                    ClarificationRequestModel.run_id == run_id,
                    ClarificationRequestModel.responded_at.is_(None),
                )
                .order_by(ClarificationRequestModel.created_at)
            )
            graph_actions: list[dict[str, Any]] = []
            for task_id, step_id in rows:
                clarification = await self._repo.get_pending_clarification(run_id, task_id)
                if clarification is not None:
                    graph_actions.append(
                        {
                            "task_id": task_id,
                            "step_id": step_id,
                            "action_type": "clarification",
                            "is_gate_approval": False,
                            "clarification_request": clarification.model_dump(mode="json"),
                        }
                    )
            return graph_actions

        actions: list[dict[str, Any]] = []
        current_step_index = run.current_step_index

        # Be resilient to stale indices by skipping completed steps.
        while current_step_index < len(run.steps) and run.steps[current_step_index].completed:
            current_step_index += 1
        if current_step_index >= len(run.steps):
            return actions
        current_step = run.steps[current_step_index]

        # Check step-level human_approval gates for the current step
        if run.routine_embedded is not None:
            routine_config = RoutineConfig.model_validate(run.routine_embedded)
            if current_step.human_approval is None:
                for step_config in routine_config.steps:
                    if step_config.id == current_step.config_id:
                        if (
                            step_config.gate is not None
                            and step_config.gate.type == GateType.HUMAN_APPROVAL
                        ):
                            task_id = current_step.tasks[0].id if current_step.tasks else ""
                            actions.append(
                                {
                                    "task_id": task_id,
                                    "step_id": current_step.id,
                                    "action_type": "approval",
                                    "approval_prompt": step_config.gate.approval_prompt,
                                    "summary_artifact": step_config.gate.summary_artifact,
                                    "is_gate_approval": True,
                                }
                            )
                        break

        # Check task-level PENDING_USER_ACTION in the current step only.
        for task in current_step.tasks:
            if task.status == TaskStatus.PENDING_USER_ACTION:
                action: dict[str, Any] = {
                    "task_id": task.id,
                    "step_id": current_step.id,
                    "action_type": task.pending_action_type,
                    "is_gate_approval": False,
                }

                if task.pending_action_type == "clarification":
                    clarification = await self._repo.get_pending_clarification(run_id, task.id)
                    if clarification:
                        action["clarification_request"] = clarification.model_dump(mode="json")

                actions.append(action)

        return actions

    # --- Recovery methods ---

    async def trigger_recovery(self, run_id: str, task_id: str, failure_context: str) -> None:
        """Trigger recovery for a task that has crashed or exhausted attempts.

        Transitions the task to RECOVERING, generates a recovery prompt,
        pauses the run, and persists the state.

        Args:
            run_id: The run ID.
            task_id: The task ID (must be in VERIFYING state).
            failure_context: Description of the failure (crash logs or max-attempts message).
        """
        import logging

        logger = logging.getLogger(__name__)

        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.TRIGGER_RECOVERY
        )
        task = self._find_task(run, task_id)

        # Transition to RECOVERING
        before_task = task
        now = self._clock.now()
        task_decision = decide_task_transition(
            task,
            TaskAction.RECOVER,
            TaskDecisionContext(now=now, failure_reason=failure_context),
        )
        if not task_decision.accepted:
            raise InvalidTransitionError(task.status.value, task_decision.reason or "recover")
        task = task_decision.task

        # Generate recovery prompt and store it in the attempt
        task_config = self._find_task_config_for_task(run, task)
        if task_config is not None and task.attempts:
            recovery_prompt = generate_recovery_prompt(
                task_config, task, failure_context, run.config
            )
            task.attempts[
                -1
            ].builder_prompt = (
                f"[RECOVERY PROMPT]\n\n{recovery_prompt.system}\n\n{recovery_prompt.user}"
            )

        task_event = legacy_task_event_from_decision(
            run_id,
            before_task,
            task_decision,
            now,
            current_attempt=task.current_attempt,
            attempt_snapshots=[attempt.model_dump(mode="json") for attempt in task.attempts],
        )
        events_to_emit: list[WorkflowEvent] = [
            task_event,
            *self._explicit_attempt_updates_from_snapshots(task_event),
        ]
        consequence = decide_legacy_recovery_consequence(
            run.status, LegacyRecoveryObservation.TRIGGERED
        )
        if consequence is not None:
            run_buffer = BufferingEmitter()
            run = self._buffer_legacy_run_decision(
                run,
                run_buffer,
                consequence.action,
                reason=consequence.reason,
                physical_stop_complete=True,
            )
            events_to_emit.extend(run_buffer.drain())

        await self._event_emitter.emit_batch(events_to_emit)
        await commit_with_event_outbox(self._session)
        logger.info(
            f"Recovery triggered for task {task_id} in run {run_id}: {failure_context[:100]}"
        )

    async def complete_recovery_retry(
        self, run_id: str, task_id: str, notes: str
    ) -> TransitionResult:
        """Complete recovery by retrying the task.

        Creates a new attempt and transitions back to BUILDING. Resumes the run.

        Args:
            run_id: The run ID.
            task_id: The task ID (must be in RECOVERING state).
            notes: Recovery agent notes explaining the retry decision.

        Returns:
            TransitionResult with new_status=BUILDING.
        """
        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.COMPLETE_RECOVERY_RETRY
        )
        task = self._find_task(run, task_id)

        # Store notes in current attempt
        if task.attempts:
            task.attempts[-1].verifier_comment = notes

        # Transition to BUILDING (creates new attempt)
        before_task = task
        now = self._clock.now()
        task_decision = decide_task_transition(
            task,
            TaskAction.RECOVERY_RETRY,
            TaskDecisionContext(now=now, new_attempt_id=str(uuid4())),
        )
        if not task_decision.accepted:
            raise InvalidTransitionError(
                task.status.value, task_decision.reason or "retry recovery"
            )
        task = task_decision.task
        result = task_decision.result

        # Populate agent snapshot on the new attempt
        if task.attempts:
            attempt = task.attempts[-1]
            attempt.agent_runner_type = run.agent_runner_type
            attempt.agent_model = run.agent_runner_config.get("model")
            attempt.agent_settings = self._sanitize_agent_runner_config(run.agent_runner_config)
            # Capture start_commit: recovery retry starts from where the previous attempt ended.
            if len(task.attempts) >= 2:
                prev_end = task.attempts[-2].end_commit
                if prev_end:
                    attempt.start_commit = prev_end

        task_event = legacy_task_event_from_decision(
            run_id,
            before_task,
            task_decision,
            now,
            current_attempt=task.current_attempt,
            attempt_snapshots=[attempt.model_dump(mode="json") for attempt in task.attempts],
        )
        events_to_emit: list[WorkflowEvent] = [
            task_event,
            *self._explicit_attempt_updates_from_snapshots(task_event),
        ]
        consequence = decide_legacy_recovery_consequence(
            run.status, LegacyRecoveryObservation.RETRY_ACCEPTED
        )
        if consequence is not None:
            run_buffer = BufferingEmitter()
            run = self._buffer_legacy_run_decision(run, run_buffer, consequence.action)
            events_to_emit.extend(run_buffer.drain())

        await self._event_emitter.emit_batch(events_to_emit)
        await commit_with_event_outbox(self._session)
        return result

    async def complete_recovery_skip(
        self, run_id: str, task_id: str, notes: str
    ) -> TransitionResult:
        """Complete recovery by skipping the task.

        Marks the task as COMPLETED with outcome 'skipped'. Resumes the run
        and advances to the next pending task.

        Args:
            run_id: The run ID.
            task_id: The task ID (must be in RECOVERING state).
            notes: Recovery agent notes explaining the skip decision.

        Returns:
            TransitionResult with new_status=COMPLETED.
        """
        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.COMPLETE_RECOVERY_SKIP
        )
        task = self._find_task(run, task_id)

        now = self._clock.now()
        before_task = task
        decision = decide_task_transition(
            task, TaskAction.RECOVERY_SKIP, TaskDecisionContext(now=now, notes=notes)
        )
        if not decision.accepted:
            raise InvalidTransitionError(task.status.value, decision.reason or "recovery skip")
        step = self._find_step_for_task(run, task_id)
        step.tasks = [decision.task if item.id == task_id else item for item in step.tasks]
        task = decision.task
        task_event = legacy_task_event_from_decision(
            run_id,
            before_task,
            decision,
            now,
            current_attempt=task.current_attempt,
            attempt_snapshots=[attempt.model_dump(mode="json") for attempt in task.attempts],
        )
        buffer = BufferingEmitter()
        for event in [
            task_event,
            *self._explicit_attempt_updates_from_snapshots(task_event),
        ]:
            buffer.emit(event)

        consequence = decide_legacy_recovery_consequence(
            run.status, LegacyRecoveryObservation.SKIP_ACCEPTED
        )
        if consequence is not None:
            run = self._buffer_legacy_run_decision(run, buffer, consequence.action)

        # Check step progression to advance to next task
        from orchestrator.workflow.engine.transitions import (
            StepDecisionContext,
            decide_step_progression,
        )

        # Load routine config if available for condition evaluation
        routine_config = None
        if run.routine_embedded is not None:
            try:
                routine_config = RoutineConfig.model_validate(run.routine_embedded)
            except Exception:
                # If routine config can't be loaded, continue without condition evaluation
                pass

        progression = decide_step_progression(
            run,
            routine_config=routine_config,
            context=StepDecisionContext(
                now=now,
                identity_seed=f"{run_id}:{task_id}:recovery_skip",
                run_config=run.config,
                artifact_conditions=await observe_step_artifact_conditions(run.worktree_path),
            ),
        )
        run = progression.run
        for event in progression.events:
            buffer.emit(event)
        if progression.run_action is not None:
            run = self._buffer_legacy_run_decision(
                run,
                buffer,
                progression.run_action,
                reason=progression.run_reason,
                physical_stop_complete=True,
            )
        completion = decide_run_completion(run)
        if completion.action is not None:
            run = self._buffer_legacy_run_decision(
                run, buffer, completion.action, physical_stop_complete=True
            )

        state = SessionStateManager()
        state.add_run(run)
        await self._persist(state, run_id, buffer)
        return decision.result

    async def complete_recovery_abandon(
        self, run_id: str, task_id: str, notes: str
    ) -> TransitionResult:
        """Complete recovery by abandoning (failing) the task.

        Marks the task as FAILED with outcome 'failed'.

        Args:
            run_id: The run ID.
            task_id: The task ID (must be in RECOVERING state).
            notes: Recovery agent notes explaining the abandon decision.

        Returns:
            TransitionResult with new_status=FAILED.
        """
        run = await self._reserve_and_reload_task_action(
            run_id, LegacyTaskRunAction.COMPLETE_RECOVERY_ABANDON
        )
        task = self._find_task(run, task_id)

        now = self._clock.now()
        decision = decide_task_transition(
            task, TaskAction.RECOVERY_ABANDON, TaskDecisionContext(now=now, notes=notes)
        )
        if not decision.accepted:
            raise InvalidTransitionError(task.status.value, decision.reason or "recovery abandon")
        task_event = legacy_task_event_from_decision(
            run_id,
            task,
            decision,
            now,
            current_attempt=decision.task.current_attempt,
            attempt_snapshots=[
                attempt.model_dump(mode="json") for attempt in decision.task.attempts
            ],
        )
        step = self._find_step_for_task(run, task_id)
        step.tasks = [decision.task if item.id == task_id else item for item in step.tasks]
        buffer = BufferingEmitter()
        for event in [task_event, *self._explicit_attempt_updates_from_snapshots(task_event)]:
            buffer.emit(event)
        consequence = decide_legacy_recovery_consequence(
            run.status, LegacyRecoveryObservation.ABANDON_ACCEPTED
        )
        if consequence is not None:
            run = self._buffer_legacy_run_decision(
                run,
                buffer,
                consequence.action,
                reason=consequence.reason,
                physical_stop_complete=True,
            )

        routine_config = (
            RoutineConfig.model_validate(run.routine_embedded)
            if run.routine_embedded is not None
            else None
        )
        progression = decide_step_progression(
            run,
            routine_config=routine_config,
            context=StepDecisionContext(
                now=now,
                identity_seed=f"{run_id}:{task_id}:recovery_abandon",
                run_config=run.config,
                artifact_conditions=await observe_step_artifact_conditions(run.worktree_path),
                failure_reason="recovery_abandoned",
            ),
        )
        run = progression.run
        for event in progression.events:
            buffer.emit(event)
        state = SessionStateManager()
        state.add_run(run)
        await self._persist(state, run_id, buffer)
        return decision.result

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
