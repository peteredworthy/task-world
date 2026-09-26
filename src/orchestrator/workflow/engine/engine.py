"""Workflow engine orchestrating task execution through the state machine."""

from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import uuid4

from orchestrator.config.enums import AgentRunnerType, ChecklistStatus, RunStatus, TaskStatus
from orchestrator.config.models import RoutineConfig
from orchestrator.state.models import Run, TaskState
from orchestrator.state.session import SessionStateManager
from orchestrator.workflow.engine.errors import GateBlockedError, InvalidTransitionError
from orchestrator.workflow.legacy_policy import (
    LegacyRunAction,
    LegacyRunContext,
    LegacyRunFacts,
    decide_legacy_run,
    legacy_run_event_from_decision,
)
from orchestrator.workflow.locks import LockManager, TaskLockedError
from orchestrator.workflow.events import (
    ChecklistGateEvaluated,
    ChecklistItemUpdated,
    GradeDetail,
    GradesEvaluated,
    StepCompleted,
    WorkflowEvent,
)
from orchestrator.workflow.engine.transitions import (
    TaskAction,
    TaskDecisionContext,
    TaskTransitionDecision,
    StepDecisionContext,
    TransitionResult,
    decide_run_completion,
    decide_step_rewind,
    decide_step_progression,
    decide_task_transition,
    legacy_task_event_from_decision,
)


class Clock(Protocol):
    """Protocol for injectable clock."""

    def now(self) -> datetime: ...


class EventEmitter(Protocol):
    """Protocol for injectable event emitter."""

    def emit(self, event: WorkflowEvent) -> None: ...


class DefaultClock:
    """Default clock using UTC time."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class NoOpEmitter:
    """Event emitter that does nothing."""

    def emit(self, event: WorkflowEvent) -> None:
        pass


class WorkflowEngine:
    """Orchestrates task execution through the state machine.

    The engine coordinates state transitions but does not execute agent calls.
    All state lives in the SessionStateManager.
    """

    # Sensitive keys that should be excluded from agent_settings snapshot
    _SENSITIVE_KEYS = {"api_key", "api_token", "password", "secret", "auth_token"}

    def __init__(
        self,
        state_manager: SessionStateManager,
        clock: Clock | None = None,
        emitter: EventEmitter | None = None,
        lock_manager: LockManager | None = None,
        auto_complete_runs: bool = True,
    ) -> None:
        self._state = state_manager
        self._clock: Clock = clock or DefaultClock()
        self._emitter: EventEmitter = emitter or NoOpEmitter()
        self._lock_manager = lock_manager
        self._auto_complete_runs = auto_complete_runs

    def _extract_model(self, agent_runner_config: dict[str, Any]) -> str | None:
        """Extract model name from agent runner config.

        Args:
            agent_runner_config: The agent runner configuration dict

        Returns:
            The model name if present, None otherwise
        """
        return agent_runner_config.get("model")

    def _sanitize_agent_runner_config(self, agent_runner_config: dict[str, Any]) -> dict[str, Any]:
        """Sanitize agent runner config by removing sensitive keys.

        Creates a copy with settings like model, temperature, max_tokens, nudge settings,
        but excludes API keys, tokens, passwords, and other secrets.

        Args:
            agent_runner_config: The agent runner configuration dict

        Returns:
            A sanitized copy of the config without sensitive keys
        """
        sanitized: dict[str, Any] = {}
        for key, value in agent_runner_config.items():
            # Skip sensitive keys (check case-insensitive)
            if any(sensitive in key.lower() for sensitive in self._SENSITIVE_KEYS):
                continue
            sanitized[key] = value

        return sanitized

    def _emit_task_status_decision(
        self,
        run_id: str,
        before: TaskState,
        decision: TaskTransitionDecision,
        *,
        start_commit: str | None = None,
        end_commit: str | None = None,
    ) -> None:
        """Record one accepted task decision from the task transition policy."""
        self._emitter.emit(
            legacy_task_event_from_decision(
                run_id,
                before,
                decision,
                self._clock.now(),
                start_commit=start_commit,
                end_commit=end_commit,
            )
        )

    def _apply_task_decision(self, run: Run, task_id: str, updated: "TaskState") -> None:
        """Install the accepted copied task after pure policy evaluation."""
        for step in run.steps:
            for index, task in enumerate(step.tasks):
                if task.id == task_id:
                    step.tasks[index] = updated
                    return
        raise InvalidTransitionError("missing task", task_id)

    def stop_run(self, run_id: str) -> Run:
        """Begin graceful shutdown of a run - move from ACTIVE to STOPPING."""
        return self._apply_legacy_run_action(run_id, LegacyRunAction.STOP)

    def cancel_run(self, run_id: str, reason: str | None = None) -> Run:
        """Cancel a run - move from ACTIVE/PAUSED/STOPPING to CANCELLED."""
        return self._apply_legacy_run_action(
            run_id, LegacyRunAction.CANCEL, reason=reason, physical_stop_complete=True
        )

    def start_run(self, run_id: str) -> Run:
        """Start a run - move from DRAFT to ACTIVE."""
        return self._apply_legacy_run_action(run_id, LegacyRunAction.START)

    def pause_run(
        self,
        run_id: str,
        reason: str = "manual_pause",
        error_detail: str | None = None,
    ) -> Run:
        """Pause a run - move from ACTIVE/STOPPING to PAUSED. Idempotent if already PAUSED."""
        return self._apply_legacy_run_action(
            run_id,
            LegacyRunAction.PAUSE,
            reason=reason,
            error_detail=error_detail,
            physical_stop_complete=True,
        )

    def resume_run(self, run_id: str) -> Run:
        """Resume a run - move from PAUSED to ACTIVE."""
        return self._apply_legacy_run_action(run_id, LegacyRunAction.RESUME)

    def _apply_legacy_run_action(
        self,
        run_id: str,
        action: LegacyRunAction,
        *,
        reason: str | None = None,
        error_detail: str | None = None,
        physical_stop_complete: bool = False,
        force_accepted_failed_task: bool = False,
    ) -> Run:
        """Apply the legacy policy to this in-memory engine state and emit its fact."""
        run = self._state.get_run(run_id)
        now = self._clock.now()
        decision = decide_legacy_run(
            LegacyRunFacts(
                status=run.status,
                pause_reason=run.pause_reason,
                last_error=run.last_error,
                executable_runner=(
                    run.agent_runner_type is not None
                    and run.agent_runner_type != AgentRunnerType.RETIRED
                ),
                all_steps_complete=(decide_run_completion(run).action == LegacyRunAction.COMPLETE),
            ),
            action,
            LegacyRunContext(
                now=now,
                reason=reason,
                error_detail=error_detail,
                physical_stop_complete=physical_stop_complete,
                force_accepted_failed_task=force_accepted_failed_task,
            ),
        )
        if not decision.accepted:
            raise InvalidTransitionError(run.status.value, decision.reason or action.value)
        if decision.no_op:
            return run
        assert decision.new_status is not None
        old_status = run.status
        changes: dict[str, Any] = {
            "status": decision.new_status,
            "pause_reason": decision.pause_reason,
            "last_error": decision.last_error,
        }
        if action == LegacyRunAction.START:
            changes["started_at"] = now
        if decision.new_status in {RunStatus.CANCELLED, RunStatus.FAILED, RunStatus.COMPLETED}:
            changes["completed_at"] = now
        if action == LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT:
            changes["completed_at"] = None
        run = run.model_copy(update=changes)
        self._state.update_run(run)
        self._emitter.emit(
            legacy_run_event_from_decision(
                run_id,
                LegacyRunFacts(status=old_status),
                decision,
                now,
            )
        )
        return run

    def escalate_requirement(
        self,
        run_id: str,
        task_id: str,
        req_id: str,
        reason: str,
    ) -> Run:
        """Flag a requirement as escalated and pause the run.

        Sets the requirement status to 'escalated' and pauses the run with
        pause_reason='requirement_escalated' so a human can modify/skip/resume.
        """
        run = self._state.get_run(run_id)
        if run.status != RunStatus.ACTIVE:
            raise InvalidTransitionError(
                run.status.value, "escalate_requirement (requires ACTIVE run)"
            )

        self._state.update_checklist_item(
            run_id, task_id, req_id, ChecklistStatus.ESCALATED, note=reason
        )
        self._emitter.emit(
            ChecklistItemUpdated(
                timestamp=self._clock.now(),
                run_id=run_id,
                event_type="checklist_item_updated",
                task_id=task_id,
                req_id=req_id,
                status=ChecklistStatus.ESCALATED,
                note=reason,
            )
        )

        return self._apply_legacy_run_action(
            run_id,
            LegacyRunAction.PAUSE,
            reason="requirement_escalated",
            error_detail=f"Requirement {req_id} escalated: {reason}",
            physical_stop_complete=True,
        )

    def start_task(
        self,
        run_id: str,
        task_id: str,
        agent_id: str = "default",
        start_commit: str | None = None,
    ) -> TransitionResult:
        """Start building a task.

        When a lock_manager is configured, acquires a lock for the given
        agent_id before transitioning.  Raises TaskLockedError if the task
        is already locked by a different agent.
        """
        if self._lock_manager is not None:
            if not self._lock_manager.acquire(task_id, agent_id, self._clock.now()):
                # Find who currently holds the lock
                raise TaskLockedError(task_id, agent_id)

        run = self._state.get_run(run_id)

        # Find which step contains this task
        task_step_index = None
        for step_idx, step in enumerate(run.steps):
            for task in step.tasks:
                if task.id == task_id:
                    task_step_index = step_idx
                    break
            if task_step_index is not None:
                break

        # Advance current_step_index past already-completed steps so the
        # engine stays in sync with executor._find_next_task() which does the
        # same skip.  This is needed after fan-out failures mark a step
        # completed + pause the run without advancing the index.
        effective_step_index = run.current_step_index
        while effective_step_index < len(run.steps) and run.steps[effective_step_index].completed:
            effective_step_index += 1
        # Reject if task belongs to a future step
        if task_step_index is not None and task_step_index > effective_step_index:
            raise InvalidTransitionError(
                f"task {task_id} in step {task_step_index}",
                f"start (current step is {effective_step_index})",
            )

        task = self._state.get_task(run_id, task_id)
        before_task = task

        decision = decide_task_transition(
            task,
            TaskAction.START_BUILDING,
            TaskDecisionContext(now=self._clock.now(), new_attempt_id=str(uuid4())),
        )
        result = decision.result

        if result.success:
            self._apply_task_decision(run, task_id, decision.task)
            task = decision.task
            # Populate agent snapshot on the newly created attempt
            if task.attempts:
                attempt = task.attempts[-1]
                attempt.agent_runner_type = run.agent_runner_type
                attempt.agent_model = self._extract_model(run.agent_runner_config)
                attempt.agent_settings = self._sanitize_agent_runner_config(run.agent_runner_config)

            self._state.update_run(run)
            self._emit_task_status_decision(
                run_id, before_task, decision, start_commit=start_commit
            )
        return result

    def submit_for_verification(
        self,
        run_id: str,
        task_id: str,
        end_commit: str | None = None,
    ) -> TransitionResult:
        """Submit task for verification (builder done).

        Raises:
            GateBlockedError: If the checklist gate does not pass.
        """
        task = self._state.get_task(run_id, task_id)
        before_task = task

        decision = decide_task_transition(
            task,
            TaskAction.SUBMIT_FOR_VERIFICATION,
            TaskDecisionContext(now=self._clock.now()),
        )
        result = decision.result
        if decision.blocking_items:
            # Emit gate evaluation event for failed gate
            self._emitter.emit(
                ChecklistGateEvaluated(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    event_type="checklist_gate_evaluated",
                    task_id=task_id,
                    passed=False,
                    blocking_items=list(decision.blocking_items),
                )
            )
            raise GateBlockedError("checklist", list(decision.blocking_items))

        # Emit gate evaluation event for successful gate
        if result.gate_result is not None:
            self._emitter.emit(
                ChecklistGateEvaluated(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    event_type="checklist_gate_evaluated",
                    task_id=task_id,
                    passed=result.gate_result.passed,
                    blocking_items=result.gate_result.blocking_items,
                )
            )

        if result.success:
            self._apply_task_decision(self._state.get_run(run_id), task_id, decision.task)
            self._state.update_run(self._state.get_run(run_id))
            self._emit_task_status_decision(run_id, before_task, decision, end_commit=end_commit)
        return result

    def complete_verification(
        self, run_id: str, task_id: str, agent_id: str = "default"
    ) -> TransitionResult:
        """Complete verification phase.

        After the task transition, checks whether the current step is now
        complete (all tasks terminal) and whether the entire run is done.
        When a lock_manager is configured, releases the lock on success.
        """
        run = self._state.get_run(run_id)
        task = self._state.get_task(run_id, task_id)
        before_task = task
        old_attempt_count = len(task.attempts)

        decision = decide_task_transition(
            task,
            TaskAction.COMPLETE_VERIFICATION,
            TaskDecisionContext(now=self._clock.now(), new_attempt_id=str(uuid4())),
        )
        result = decision.result
        if result.success:
            self._apply_task_decision(run, task_id, decision.task)
            task = decision.task

        # If a new attempt was created (revision), populate agent snapshot
        if result.success and len(task.attempts) > old_attempt_count:
            attempt = task.attempts[-1]
            attempt.agent_runner_type = run.agent_runner_type
            attempt.agent_model = self._extract_model(run.agent_runner_config)
            attempt.agent_settings = self._sanitize_agent_runner_config(run.agent_runner_config)

        if result.grade_result is not None:
            self._emitter.emit(
                GradesEvaluated(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    event_type="grades_evaluated",
                    task_id=task_id,
                    passed=result.grade_result.passed,
                    failing_items=result.grade_result.failing_items,
                    grade_details=[
                        GradeDetail(
                            req_id=item.req_id,
                            grade=item.grade,
                            grade_reason=item.grade_reason,
                        )
                        for item in task.checklist
                    ],
                )
            )

        if result.success:
            self._emit_task_status_decision(run_id, before_task, decision)

            # --- Step and Run completion cascade ---
            prev_step_index = run.current_step_index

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
                    now=self._clock.now(),
                    identity_seed=f"{run_id}:{task_id}:{task.current_attempt}:verification",
                    run_config=run.config,
                ),
            )
            step_changed = progression.changed
            run = progression.run
            self._state.update_run(run)
            for event in progression.events:
                self._emitter.emit(event)
            if progression.run_action is not None:
                run = self._apply_legacy_run_action(
                    run_id,
                    progression.run_action,
                    reason=progression.run_reason,
                    error_detail=progression.run_error,
                    physical_stop_complete=True,
                )

            if step_changed:
                # Emit StepCompleted for each newly completed step
                for i in range(prev_step_index, run.current_step_index + 1):
                    step = run.steps[i]
                    if step.completed:
                        self._emitter.emit(
                            StepCompleted(
                                timestamp=self._clock.now(),
                                run_id=run_id,
                                event_type="step_completed",
                                step_index=i,
                                step_id=step.id,
                            )
                        )

                if self._auto_complete_runs:
                    # Check if the entire run is done
                    completion = decide_run_completion(run)
                    if completion.action is not None:
                        run = self._apply_legacy_run_action(
                            run_id,
                            completion.action,
                            reason=completion.reason,
                            physical_stop_complete=True,
                        )

            self._state.update_run(run)

            # Release lock only on terminal states (COMPLETED, FAILED).
            # Revisions (back to BUILDING) keep the lock held.
            if self._lock_manager is not None and result.new_status in (
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
            ):
                self._lock_manager.release(task_id, agent_id)

        return result

    def force_accept(self, run_id: str, task_id: str) -> TransitionResult:
        """Override failed verification and mark task as COMPLETED.

        Bypasses grade evaluation. Handles step/run completion cascade.
        """
        run = self._state.get_run(run_id)
        task = self._state.get_task(run_id, task_id)
        old_status = task.status
        before_task = task

        decision = decide_task_transition(
            task,
            TaskAction.FORCE_ACCEPT,
            TaskDecisionContext(now=self._clock.now()),
        )
        result = decision.result
        if not result.success:
            return result
        self._apply_task_decision(run, task_id, decision.task)
        task = decision.task

        self._emit_task_status_decision(run_id, before_task, decision)

        prev_step_index = run.current_step_index
        routine_config = None
        if run.routine_embedded is not None:
            try:
                routine_config = RoutineConfig.model_validate(run.routine_embedded)
            except Exception:
                pass

        # A failed run may reopen only after accepting an override of a failed task.
        if run.status == RunStatus.FAILED:
            if old_status != TaskStatus.FAILED:
                raise InvalidTransitionError(old_status.value, "force accept failed run")
            run = self._apply_legacy_run_action(
                run_id,
                LegacyRunAction.REOPEN_AFTER_FORCE_ACCEPT,
                force_accepted_failed_task=True,
            )

        progression = decide_step_progression(
            run,
            routine_config=routine_config,
            context=StepDecisionContext(
                now=self._clock.now(),
                identity_seed=f"{run_id}:{task_id}:{task.current_attempt}:force_accept",
                run_config=run.config,
            ),
        )
        step_changed = progression.changed
        run = progression.run
        self._state.update_run(run)
        for event in progression.events:
            self._emitter.emit(event)
        if progression.run_action is not None:
            run = self._apply_legacy_run_action(
                run_id,
                progression.run_action,
                reason=progression.run_reason,
                error_detail=progression.run_error,
                physical_stop_complete=True,
            )

        if step_changed:
            for i in range(prev_step_index, run.current_step_index + 1):
                step = run.steps[i]
                if step.completed:
                    self._emitter.emit(
                        StepCompleted(
                            timestamp=self._clock.now(),
                            run_id=run_id,
                            event_type="step_completed",
                            step_index=i,
                            step_id=step.id,
                        )
                    )

        if self._auto_complete_runs:
            completion = decide_run_completion(run)
            if completion.action is not None:
                run = self._apply_legacy_run_action(
                    run_id,
                    completion.action,
                    reason=completion.reason,
                    physical_stop_complete=True,
                )
        self._state.update_run(run)
        return result

    def transition_backward(
        self, run_id: str, target_step_index: int, reason: str | None = None
    ) -> Run:
        """Transition backward to an earlier step.

        Args:
            run_id: The run ID
            target_step_index: The step index to transition to (must be < current_step_index)
            reason: Optional reason for the backward transition

        Returns:
            The updated run

        Raises:
            InvalidTransitionError: If target step is invalid or not before current step
        """
        run = self._state.get_run(run_id)
        decision = decide_step_rewind(run, target_step_index, reason, self._clock.now())
        if not decision.accepted or decision.event is None:
            raise InvalidTransitionError(
                f"step-{run.current_step_index}",
                decision.reason or f"step-{target_step_index}",
            )
        self._state.update_run(decision.run)
        self._emitter.emit(decision.event)
        return decision.run
