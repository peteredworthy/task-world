"""Graph run lifecycle requests and readback at the signal boundary."""

from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    RunModel,
    RunRepository,
    create_wired_event_store_v2,
    commit_with_event_outbox,
)
from orchestrator.graph_runtime.clarifications import (
    enqueue_graph_clarification_resume,
    read_latest_graph_clarification_answer_id,
    read_pending_graph_clarifications,
)
from orchestrator.graph_runtime.store import GraphEventStore
from orchestrator.graph_runtime.lifecycle_view import (
    GraphRunLifecycleView,
    read_graph_lifecycle_view,
)
from orchestrator.state import Run
from orchestrator.workflow import (
    AgentChangedEvent,
    EventSignalTransport,
    InvalidTransitionError,
    PersistentEventEmitter,
    SignalQueue,
    SignalTransport,
    WorkflowSignal,
    ensure_executable_agent_runner,
)


class _Clock(Protocol):
    def now(self) -> datetime: ...


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class GraphRunLifecycleService:
    """Enqueue graph lifecycle signals and return the pre-application run row."""

    def __init__(
        self,
        session: AsyncSession,
        signal_transport: SignalTransport | None = None,
        *,
        clock: _Clock | None = None,
        event_emitter: PersistentEventEmitter | None = None,
    ) -> None:
        self._session = session
        self._runs = RunRepository(session)
        store = create_wired_event_store_v2(session)
        self._clock = clock or _SystemClock()
        self._event_emitter = event_emitter or PersistentEventEmitter(store)
        self._signals = SignalQueue(
            signal_transport if signal_transport is not None else EventSignalTransport(store)
        )

    async def get_run(self, run_id: str) -> Run:
        return await self._runs.get(run_id)

    async def routine_snapshots(self, run_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Fetch embedded graph plans in one query for run-list summaries."""
        if not run_ids:
            return {}
        rows = (
            await self._session.execute(
                select(RunModel.id, RunModel.routine_embedded).where(RunModel.id.in_(run_ids))
            )
        ).all()
        return {run_id: embedded for run_id, embedded in rows if isinstance(embedded, dict)}

    async def lifecycle_view(self, run_id: str) -> GraphRunLifecycleView:
        return await read_graph_lifecycle_view(self._session, run_id)

    async def start_run(self, run_id: str) -> Run:
        run = await self.get_run(run_id)
        if run.execution_mode != "graph":
            raise InvalidTransitionError("legacy lifecycle", "graph start")
        view = await self.lifecycle_view(run_id)
        if "start" not in view.available_actions:
            raise InvalidTransitionError(view.status, "start")
        ensure_executable_agent_runner(run.agent_runner_type)
        await self._signals.enqueue(run_id, WorkflowSignal.RUN_START)
        await commit_with_event_outbox(self._session)
        return run

    async def pause_run(
        self, run_id: str, reason: str = "manual_pause", error_detail: str | None = None
    ) -> Run:
        run = await self.get_run(run_id)
        if run.execution_mode != "graph":
            raise InvalidTransitionError("legacy lifecycle", "graph pause")
        view = await self.lifecycle_view(run_id)
        if "pause" not in view.available_actions:
            raise InvalidTransitionError(view.status, "paused")
        payload: dict[str, Any] = {"reason": reason}
        if error_detail:
            payload["error_detail"] = error_detail
        await self._signals.enqueue(run_id, WorkflowSignal.PAUSE, payload)
        await commit_with_event_outbox(self._session)
        return run

    async def cancel_run(self, run_id: str, reason: str | None = None) -> Run:
        run = await self.get_run(run_id)
        if run.execution_mode != "graph":
            raise InvalidTransitionError("legacy lifecycle", "graph cancel")
        view = await self.lifecycle_view(run_id)
        if view.status == "cancelled":
            return run
        if "cancel" not in view.available_actions:
            raise InvalidTransitionError(view.status, "cancelled")
        await self._signals.enqueue(
            run_id, WorkflowSignal.CANCEL, {"reason": reason} if reason else None
        )
        await commit_with_event_outbox(self._session)
        return run

    async def resume_run(
        self,
        run_id: str,
        *,
        agent_runner_type: AgentRunnerType | None = None,
        agent_runner_config: dict[str, object] | None = None,
        resume_strategy: str | None = None,
        operator_request_id: str | None = None,
    ) -> Run:
        run = await self.get_run(run_id)
        if run.execution_mode != "graph":
            raise InvalidTransitionError("legacy lifecycle", "graph resume")
        view = await self.lifecycle_view(run_id)
        if resume_strategy not in {None, "continue"}:
            raise InvalidTransitionError(
                view.status, "graph resume supports only continue strategy"
            )
        if "resume" not in view.available_actions:
            raise InvalidTransitionError(view.status, "resume")
        if view.run_state == "failed" and not operator_request_id:
            raise InvalidTransitionError(view.status, "operator resume requires request identity")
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
        await self._signals.enqueue(run_id, WorkflowSignal.RESUME, payload or None)
        await commit_with_event_outbox(self._session)
        return run

    async def apply_graph_runner_selection(
        self,
        run_id: str,
        *,
        agent_runner_type: AgentRunnerType | None,
        agent_runner_config: dict[str, object] | None,
    ) -> Run:
        """Persist runner metadata before graph resume acceptance and driver arming."""
        run = await self.get_run(run_id)
        if run.execution_mode != "graph":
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
            await self._event_emitter.emit(
                AgentChangedEvent(
                    timestamp=self._clock.now(),
                    run_id=run_id,
                    old_agent=old_type or AgentRunnerType.CLI_SUBPROCESS,
                    new_agent=new_type,
                    old_agent_runner_config=old_config,
                    new_agent_runner_config=new_config,
                    reason="user_changed_on_graph_resume",
                )
            )
            await commit_with_event_outbox(self._session)
        return await self.get_run(run_id)

    async def has_pending_clarification_lifecycle(self, run_id: str) -> bool:
        if await read_pending_graph_clarifications(self._session, run_id):
            return True
        signals = await self._signals.pending(run_id)
        return any(
            signal.signal_type == WorkflowSignal.PAUSE
            and (signal.payload or {}).get("reason") == "awaiting_user_input"
            for signal in signals
        )

    async def enqueue_clarification_resume(
        self, run_id: str, clarification_request_id: str | None = None
    ) -> bool:
        """Request continuation for an identified accepted graph answer."""
        await self.get_run(run_id)
        if clarification_request_id is None:
            clarification_request_id = await read_latest_graph_clarification_answer_id(
                self._session, run_id
            )
        if not clarification_request_id:
            return False
        accepted = await enqueue_graph_clarification_resume(
            self._session, self._signals, run_id, clarification_request_id
        )
        if not accepted:
            return False
        await commit_with_event_outbox(self._session)
        return True

    async def get_pending_actions(self, run_id: str) -> list[dict[str, Any]]:
        """Read graph clarification actions in the existing API response shape."""
        return [
            {
                "task_id": item.task_id,
                "step_id": item.step_id or item.task_id,
                "action_type": "clarification",
                "is_gate_approval": False,
                "clarification_request": {
                    "id": item.request_id,
                    "run_id": run_id,
                    "task_id": item.task_id,
                    "attempt_num": item.attempt_num,
                    "questions": [question.model_dump(mode="json") for question in item.questions],
                    "created_at": item.requested_at,
                    "responded_at": None,
                },
            }
            for item in await read_pending_graph_clarifications(self._session, run_id)
        ]

    async def summary_states(self, run_id: str) -> tuple[dict[str, str], dict[str, str]]:
        """Read current bounded graph task and node states for run summaries."""
        snapshot = await GraphEventStore(self._session).read_current_projection_snapshot(run_id)
        if snapshot is None:
            return {}, {}
        task_states = dict(snapshot.task_states)
        node_states = dict(snapshot.node_states)
        return task_states, node_states
