"""Graph run lifecycle requests and readback at the signal boundary."""

import json
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    EventV2Model,
    GraphNodeDetailSummaryModel,
    GraphNodeDetailSummaryCheckpointModel,
    RunModel,
    RunRepository,
    create_wired_event_store_v2,
    commit_with_event_outbox,
)
from orchestrator.graph_runtime.clarifications import (
    enqueue_graph_clarification_resume,
    skip_graph_clarification_for_resume,
    read_latest_graph_clarification_answer_id,
    read_pending_graph_clarifications,
)
from orchestrator.graph_runtime.store import (
    GRAPH_READ_CONTRACT_REVISION,
    READ_CONTRACT_KEY,
    GraphEventStore,
    GraphReadModelUnavailable,
    graph_aggregate_id,
)
from orchestrator.graph_runtime.lifecycle_acceptance import has_pending_graph_activation
from orchestrator.graph_runtime.lifecycle_view import (
    GraphRunLifecycleView,
    read_graph_lifecycle_view,
)
from orchestrator.graph import GradeRow, effective_node_max_attempts, TaskVerificationAuthority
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


class GraphResumeConfirmationRequiredError(ValueError):
    """Operator resume would skip durable unanswered questions."""


class GraphTaskAttemptOutcome(BaseModel):
    """A maintained canonical report outcome for one task attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    attempt_num: int = Field(ge=0)
    outcome: str | None = None


class GraphTaskWorkValue(BaseModel):
    """Bounded immutable execution provenance used before comparing local counters."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    node_id: str
    kind: Literal["worker", "verifier", "planner"]
    attempt_number: int = Field(ge=0, strict=True)
    work_position: int | None = Field(default=None, ge=0, strict=True)
    ready_position: int | None = Field(default=None, ge=0, strict=True)
    candidate_work_position: int | None = Field(default=None, ge=0, strict=True)
    ready: bool = False
    candidate_ids: tuple[str, ...] = ()

    @property
    def position(self) -> int | None:
        return self.ready_position if self.ready else self.work_position


def current_task_work_owners(
    facts: tuple[GraphTaskWorkValue, ...],
    authority: TaskVerificationAuthority,
    *,
    accepted: bool = False,
) -> frozenset[str] | None:
    """Choose the current candidate/execution family; counters never order families."""
    workers = [fact for fact in facts if fact.kind == "worker"]
    candidate_position = authority.candidate_position
    producer = next((fact for fact in facts if fact.node_id == authority.candidate_node_id), None)
    producer_position = producer.candidate_work_position if producer is not None else None
    if authority.candidate_id is not None and (
        producer_position is None
        or (
            authority.candidate_work_position is not None
            and producer_position != authority.candidate_work_position
        )
    ):
        return None
    # Receipts may arrive after successor work. Order work by the exact
    # candidate-producing incarnation rather than its late acceptance position.
    if producer_position is not None:
        candidate_position = producer_position
    replacement_workers = [
        fact
        for fact in workers
        if fact.position is not None
        and (candidate_position is None or fact.position > candidate_position)
    ]

    def latest(values: list[GraphTaskWorkValue]) -> GraphTaskWorkValue | None:
        positioned = [fact for fact in values if fact.position is not None]
        if positioned:
            position = max(fact.position for fact in positioned if fact.position is not None)
            values = [fact for fact in positioned if fact.position == position]
        return values[0] if len(values) == 1 else None

    if replacement_workers and not accepted:
        worker = latest(replacement_workers)
        return frozenset([worker.node_id]) if worker is not None else None
    worker = next((fact for fact in workers if fact.node_id == authority.candidate_node_id), None)
    if worker is None and authority.candidate_id is None and workers:
        worker = latest(workers)
        if worker is None:
            return None
    if worker is None and authority.candidate_id is not None:
        return None
    report_owner = next((fact for fact in facts if fact.node_id == authority.node_id), None)
    verifier_position = authority.report_position
    if verifier_position is None:
        verifier_position = (
            report_owner.position if report_owner is not None else authority.candidate_position
        )
    verifiers = [
        fact
        for fact in facts
        if fact.kind == "verifier"
        and (
            fact.node_id == authority.node_id
            or (
                not accepted
                and fact.position is not None
                and (verifier_position is None or fact.position > verifier_position)
                and (
                    (authority.candidate_record_id or authority.candidate_id) in fact.candidate_ids
                    or not fact.candidate_ids
                )
            )
        )
    ]
    verifier = latest(verifiers)
    if verifiers and verifier is None:
        return None
    return frozenset(fact.node_id for fact in (worker, verifier) if fact is not None)


class GraphTaskProgressValue(BaseModel):
    """Canonical bounded task progress, separate from legacy task attempt rows."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    step_id: str | None = None
    task_id: str | None = None
    title: str | None = None
    attempt_number: int = Field(ge=0)
    max_attempts: int | None = Field(default=None, ge=1)
    attempts: tuple[GraphTaskAttemptOutcome, ...] = ()
    grades: tuple[GradeRow, ...] = ()
    disposition: str | None = None
    blockers: tuple[str, ...] = ()
    node_states: dict[str, str | None] = Field(default_factory=dict)


class GraphTaskUnitProgressValue(BaseModel):
    """A task unit's phase and attempt N of M, authoritative for its region."""

    model_config = ConfigDict(frozen=True, extra="ignore")
    status: Literal["open", "closed", "exhausted", "escalating"]
    phase: Literal[
        "pending",
        "building",
        "verifying",
        "recovering",
        "pending_user_action",
        "completed",
        "failed",
    ]
    revision: int = Field(ge=1)
    revision_budget: int = Field(ge=1)
    attempts: tuple[GraphTaskAttemptOutcome, ...] = ()


class GraphShutdownResumeIdentity(BaseModel):
    """The specific canonical shutdown pause authorized for automatic continuation."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    run_id: str
    pause_event_id: str
    pause_position: int = Field(ge=1, strict=True)


async def read_graph_shutdown_resume_identity(
    session: AsyncSession, run_id: str
) -> GraphShutdownResumeIdentity | None:
    view = await read_graph_lifecycle_view(session, run_id)
    if view.status != "paused" or view.pause_kind != "system_shutdown":
        return None
    run = await RunRepository(session).get(run_id)
    if run.agent_runner_type not in {
        AgentRunnerType.OPENHANDS_LOCAL,
        AgentRunnerType.OPENHANDS_DOCKER,
        AgentRunnerType.CLI_SUBPROCESS,
        AgentRunnerType.CODEX_SERVER,
    }:
        return None
    if await read_pending_graph_clarifications(session, run_id):
        return None
    row = (
        await session.execute(
            select(
                func.json_extract(EventV2Model.payload, "$.event_id"),
                EventV2Model.version,
                EventV2Model.position,
            )
            .where(
                EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                EventV2Model.event_type == "run_lifecycle_changed",
                func.json_extract(EventV2Model.payload, "$.payload.to_state") == "paused",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None or not isinstance(row[0], str):
        return None
    later_pause = await session.scalar(
        select(EventV2Model.position)
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "signal_enqueued",
            EventV2Model.position > row[2],
            func.json_extract(EventV2Model.payload, "$.signal_type") == "pause",
            func.coalesce(func.json_extract(EventV2Model.payload, "$.payload.reason"), "")
            != "server_shutdown",
        )
        .limit(1)
    )
    if later_pause is not None:
        return None
    return GraphShutdownResumeIdentity(
        run_id=run_id, pause_event_id=str(row[0]), pause_position=row[1]
    )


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
        view = await self.lifecycle_view(run_id)
        if "pause" not in view.available_actions:
            raise InvalidTransitionError(view.status, "paused")
        await self._enqueue_pause(run_id, reason, error_detail)
        return run

    async def pause_undriven_run(
        self, run_id: str, *, reason: str, error_detail: str | None = None
    ) -> bool:
        """Pause a run that its driver refused, lost or cannot take further.

        Unlike an operator's pause this also applies while the run is still
        ``resuming``, which would otherwise keep a refused run there with no
        driver and no reason. A stop that is already pending keeps its own
        reason. Returns whether a pause was requested.
        """
        view = await self.lifecycle_view(run_id)
        if view.pending_stop or view.run_state not in {"active", "resuming"}:
            return False
        await self._enqueue_pause(run_id, reason, error_detail)
        return True

    async def _enqueue_pause(self, run_id: str, reason: str, error_detail: str | None) -> None:
        payload: dict[str, Any] = {"reason": reason}
        if error_detail:
            payload["error_detail"] = error_detail
        await self._signals.enqueue(run_id, WorkflowSignal.PAUSE, payload)
        await commit_with_event_outbox(self._session)

    async def cancel_run(self, run_id: str, reason: str | None = None) -> Run:
        run = await self.get_run(run_id)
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

    async def enqueue_shutdown_resume(self, run_id: str) -> bool:
        """Continue only an unchanged identified shutdown pause with its existing runner."""
        identity = await read_graph_shutdown_resume_identity(self._session, run_id)
        if identity is None or await has_pending_graph_activation(self._session, run_id):
            return False
        await self._signals.enqueue(
            run_id,
            WorkflowSignal.RESUME,
            {"source": "system_shutdown", "shutdown_identity": identity.model_dump(mode="json")},
        )
        await commit_with_event_outbox(self._session)
        return True

    async def resume_run(
        self,
        run_id: str,
        *,
        agent_runner_type: AgentRunnerType | None = None,
        agent_runner_config: dict[str, object] | None = None,
        resume_strategy: str | None = None,
        operator_request_id: str | None = None,
        confirm_skip_clarifications: bool = False,
    ) -> Run:
        run = await self.get_run(run_id)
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
        pending = await read_pending_graph_clarifications(self._session, run_id)
        if pending and not confirm_skip_clarifications:
            raise GraphResumeConfirmationRequiredError(
                "Continue without answering the pending clarification questions?"
            )
        for clarification in pending:
            await skip_graph_clarification_for_resume(
                self._session,
                self._signals,
                run_id=run_id,
                clarification=clarification,
                confirmed_at=self._clock.now(),
            )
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
                    "step_id": item.step_id,
                    "node_id": item.node_id,
                    "execution_id": item.execution_id,
                    "attempt_num": item.attempt_num,
                    "questions": [question.model_dump(mode="json") for question in item.questions],
                    "created_at": item.requested_at,
                    "responded_at": None,
                },
            }
            for item in await read_pending_graph_clarifications(self._session, run_id)
        ]

    async def read_actionable_actions(self, run_id: str) -> list[dict[str, Any]] | None:
        """Read all actionable requests; None means the current readback is incomplete."""
        await self.get_run(run_id)
        store = GraphEventStore(self._session)
        try:
            view = await self.lifecycle_view(run_id)
            if view.run_state in {"completed", "failed", "cancelled"}:
                return []
            snapshot = await store.read_current_projection_snapshot(run_id)
            if snapshot is None:
                return [] if view.status == "draft" else None
            contract = snapshot.decisions.get(READ_CONTRACT_KEY)
            collections = (
                cast(dict[str, Any], contract).get("collections")
                if isinstance(contract, dict)
                else None
            )
            if not isinstance(collections, dict):
                return None
            for key in ("decisions", "node_states", "lease_view"):
                meta = cast(dict[str, Any], collections).get(key)
                if (
                    not isinstance(meta, dict)
                    or cast(dict[str, Any], meta).get("truncated") is not False
                ):
                    return None
            actions = await self.get_pending_actions(run_id)
            active = {
                cast(dict[str, Any], item).get("node_id")
                for item in cast(list[Any], snapshot.lease_view.get("active", []))
                if isinstance(item, dict)
            }
            gates = list(cast(list[Any], snapshot.decisions.get("pending_gates", [])))
            present = {
                cast(dict[str, Any], item).get("node_id")
                for item in gates
                if isinstance(item, dict)
            }
            # A deferral leaves the lease live but the bounded decision view
            # drops the node after recording its first disposition.
            for active_node in active - present:
                if not isinstance(active_node, str):
                    return None
                latest = (
                    await self._session.execute(
                        select(
                            EventV2Model.event_type,
                            func.json_extract(EventV2Model.payload, "$.payload.decision"),
                        )
                        .where(
                            EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                            EventV2Model.event_type.in_(
                                ["approval_decision_recorded", "authority_decision_recorded"]
                            ),
                            func.json_extract(EventV2Model.payload, "$.payload.node_id")
                            == active_node,
                        )
                        .order_by(EventV2Model.position.desc())
                        .limit(1)
                    )
                ).one_or_none()
                if latest is not None and latest[1] == "deferred":
                    gates.append(
                        {
                            "node_id": active_node,
                            "gate_type": "authority_request"
                            if latest[0] == "authority_decision_recorded"
                            else "human_approval",
                        }
                    )
            for raw_gate in gates:
                if not isinstance(raw_gate, dict):
                    return None
                gate = cast(dict[str, Any], raw_gate)
                node_id = gate.get("node_id")
                if not isinstance(node_id, str):
                    return None
                if snapshot.node_states.get(node_id) != "running" or node_id not in active:
                    continue
                request_type = (
                    "authority_request_record"
                    if gate.get("gate_type") == "authority_request"
                    else "decision_request"
                )
                accepted_request = (
                    await self._session.execute(
                        select(
                            EventV2Model.position,
                            func.json_extract(EventV2Model.payload, "$.payload.value"),
                        )
                        .where(
                            EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                            EventV2Model.event_type == "output_record_accepted",
                            func.json_extract(EventV2Model.payload, "$.payload.producer_node_id")
                            == node_id,
                            func.json_extract(EventV2Model.payload, "$.payload.record_type")
                            == request_type,
                        )
                        .order_by(EventV2Model.position.desc())
                        .limit(1)
                    )
                ).one_or_none()
                # A request from an earlier lease cannot certify a reopened gate.
                # Until request-to-lease identity is available, disclose uncertainty.
                lease_count = await self._session.scalar(
                    select(func.count())
                    .select_from(EventV2Model)
                    .where(
                        EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                        EventV2Model.event_type == "lease_granted",
                        func.json_extract(EventV2Model.payload, "$.payload.node_id") == node_id,
                    )
                )
                if accepted_request is None or lease_count != 1:
                    return None
                raw_request = accepted_request[1]
                request_value: Any = (
                    json.loads(raw_request) if isinstance(raw_request, str) else raw_request
                )
                details: dict[str, Any] = {"gate_type": gate.get("gate_type") or "human_approval"}
                if isinstance(request_value, dict):
                    for key in (
                        "options",
                        "default_option",
                        "consequence_summary",
                        "requested_authority",
                        "target_node_id",
                        "target_region_id",
                        "expires_at",
                    ):
                        if key in request_value:
                            details[key] = cast(dict[str, Any], request_value)[key]
                prompt = gate.get("prompt")
                if prompt is None:
                    prompt = await self._session.scalar(
                        select(func.json_extract(EventV2Model.payload, "$.payload.prompt"))
                        .where(
                            EventV2Model.aggregate_id == graph_aggregate_id(run_id),
                            EventV2Model.event_type == "node_created",
                            func.json_extract(EventV2Model.payload, "$.payload.node_id") == node_id,
                        )
                        .order_by(EventV2Model.position.desc())
                        .limit(1)
                    )
                actions.append(
                    {
                        "task_id": node_id,
                        "step_id": node_id,
                        "node_id": node_id,
                        "action_type": "approval",
                        "is_gate_approval": True,
                        "approval_prompt": prompt,
                        "details": details,
                    }
                )
            actions.extend(
                _exhausted_unit_action(cast(dict[str, Any], unit))
                for unit in cast(list[Any], snapshot.decisions.get("exhausted_units", []))
                if isinstance(unit, dict)
            )
            return actions
        except GraphReadModelUnavailable:
            return None

    async def summary_states(self, run_id: str) -> tuple[dict[str, str], dict[str, str]]:
        """Read current bounded graph task and node states for run summaries."""
        snapshot = await GraphEventStore(self._session).read_current_projection_snapshot(run_id)
        if snapshot is None:
            return {}, {}
        contract = snapshot.decisions.get(READ_CONTRACT_KEY)
        collections = (
            cast(dict[str, Any], contract).get("collections")
            if isinstance(contract, dict)
            else None
        )
        for field in ("task_states", "node_states"):
            metadata = (
                cast(dict[str, Any], collections).get(field)
                if isinstance(collections, dict)
                else None
            )
            if (
                not isinstance(metadata, dict)
                or cast(dict[str, Any], metadata).get("truncated") is not False
            ):
                raise GraphReadModelUnavailable(
                    run_id, "graph", "summary_incomplete", current_position=snapshot.position
                )
        task_states = dict(snapshot.task_states)
        node_states = dict(snapshot.node_states)
        return task_states, node_states

    async def task_unit_progress(self, run_id: str) -> dict[str, GraphTaskUnitProgressValue]:
        """Read each task unit's phase and attempts from the current snapshot."""
        snapshot = await GraphEventStore(self._session).read_current_projection_snapshot(run_id)
        if snapshot is None:
            return {}
        units = snapshot.decisions.get("task_units", [])
        if not isinstance(units, list):
            return {}
        progress: dict[str, GraphTaskUnitProgressValue] = {}
        for raw in cast(list[Any], units):
            if not isinstance(raw, dict):
                continue
            unit = cast(dict[str, Any], raw)
            unit_id = unit.get("unit_id")
            if not isinstance(unit_id, str):
                continue
            try:
                progress[unit_id] = GraphTaskUnitProgressValue.model_validate(unit)
            except ValidationError:
                continue
        return progress

    async def task_progress(self, run_id: str) -> dict[str, GraphTaskProgressValue]:
        """Read bounded maintained task progress; never repair or replay on an API read."""
        store = GraphEventStore(self._session)
        snapshot = await store.read_current_projection_snapshot(run_id)
        if snapshot is None:
            return {}
        checkpoint = await self._session.get(GraphNodeDetailSummaryCheckpointModel, run_id)
        if checkpoint is None or checkpoint.position != snapshot.position:
            return {}
        result = await self._session.execute(
            select(GraphNodeDetailSummaryModel)
            .where(GraphNodeDetailSummaryModel.run_id == run_id)
            .where(GraphNodeDetailSummaryModel.kind.in_(["worker", "verifier"]))
            .order_by(GraphNodeDetailSummaryModel.node_id)
            .limit(2049)
        )
        rows = list(result.scalars().all())
        if len(rows) > 2048:
            return {}
        # Node summaries carry additional typed failure facts at this contract
        # revision. A current snapshot cannot certify independently stale rows.
        for row in rows:
            contract = (row.prompt_summary or {}).get(READ_CONTRACT_KEY)
            if not isinstance(contract, dict):
                return {}
            if cast(dict[str, Any], contract).get("revision") != GRAPH_READ_CONTRACT_REVISION:
                return {}
        runnable_regions = {
            row.task_region_id for row in rows if row.node_id in snapshot.ready_nodes
        }
        authoritative_progress_regions = {
            region
            for region, state in snapshot.task_states.items()
            if state in {"accepted", "in_progress"}
        }
        authority_values = snapshot.decisions.get("task_verifications")
        if not isinstance(authority_values, dict):
            return {}
        try:
            authorities = {
                region: TaskVerificationAuthority.model_validate(value)
                for region, value in cast(dict[str, Any], authority_values).items()
            }
        except ValidationError:
            return {}
        # A supported generic candidate may be emitted by a fan-out planner.
        # Fetch only exact missing candidate producers, never all planner history.
        present_node_ids = {row.node_id for row in rows}
        missing_producer_ids = {
            authority.candidate_node_id
            for authority in authorities.values()
            if authority.candidate_node_id is not None
            and authority.candidate_node_id not in present_node_ids
        }
        if missing_producer_ids:
            producer_result = await self._session.execute(
                select(GraphNodeDetailSummaryModel)
                .where(GraphNodeDetailSummaryModel.run_id == run_id)
                .where(GraphNodeDetailSummaryModel.node_id.in_(missing_producer_ids))
                .limit(101)
            )
            producer_rows = producer_result.scalars().all()
            if len(producer_rows) > 100:
                return {}
            for row in producer_rows:
                contract = (row.prompt_summary or {}).get(READ_CONTRACT_KEY)
                if (
                    not isinstance(contract, dict)
                    or cast(dict[str, Any], contract).get("revision")
                    != GRAPH_READ_CONTRACT_REVISION
                ):
                    return {}
            rows.extend(producer_rows)
        facts_by_region: dict[str, list[GraphTaskWorkValue]] = {}
        unavailable_work_regions: set[str] = set()
        for row in rows:
            if row.task_region_id is None:
                continue
            progress = (row.prompt_summary or {}).get("task_progress", {})
            if not isinstance(progress, dict):
                continue
            progress = cast(dict[str, Any], progress)
            if not isinstance(progress.get("step_id"), str) or not isinstance(
                progress.get("task_id"), str
            ):
                unavailable_work_regions.add(row.task_region_id)
            authority = authorities.get(row.task_region_id)
            candidate_records = [
                record
                for record in row.output_records
                if authority is not None
                and record.get("record_id") == authority.candidate_record_id
            ]
            candidate_work_position = (
                candidate_records[0].get("producer_work_position")
                if len(candidate_records) == 1
                else None
            )
            try:
                fact = GraphTaskWorkValue.model_validate(
                    {
                        "node_id": row.node_id,
                        "kind": row.kind,
                        "attempt_number": progress.get("attempt_number"),
                        "work_position": progress.get("work_started_position"),
                        "ready_position": progress.get("ready_position"),
                        "candidate_work_position": candidate_work_position,
                        "ready": row.node_id in snapshot.ready_nodes,
                        "candidate_ids": tuple(
                            record_id
                            for port, records in row.input_ports.items()
                            if port in {"candidate", "candidate_under_test"}
                            for record_id in records
                        ),
                    }
                )
            except ValidationError:
                if (
                    row.node_id in snapshot.ready_nodes
                    or progress.get("work_started_position") is not None
                ):
                    unavailable_work_regions.add(row.task_region_id)
                continue
            if fact.ready and fact.ready_position is None:
                unavailable_work_regions.add(row.task_region_id)
            facts_by_region.setdefault(row.task_region_id, []).append(fact)
        current_owners = {
            region: current_task_work_owners(
                tuple(facts_by_region.get(region, [])),
                authority,
                accepted=snapshot.task_states.get(region) == "accepted",
            )
            for region, authority in authorities.items()
        }
        matched_current_reports: set[str] = set()
        progress_by_region: dict[str, dict[str, Any]] = {}
        policy_owners: dict[str, tuple[int, bool]] = {}
        for row in rows:
            if row.task_region_id is None:
                continue
            value = (row.prompt_summary or {}).get("task_progress", {})
            if not isinstance(value, dict):
                continue
            value = cast(dict[str, Any], value)
            attempt = value.get("attempt_number")
            if type(attempt) is not int or attempt < 0:
                continue
            region = progress_by_region.setdefault(
                row.task_region_id,
                {
                    "step_id": value.get("step_id"),
                    "task_id": value.get("task_id"),
                    "title": value.get("title"),
                    "attempt_number": 0,
                    "blockers": [],
                    "node_states": {},
                    "attempts": {},
                    "grades_by_attempt": {},
                    "reports_by_attempt": {},
                    "disposition": None,
                },
            )
            if (region["step_id"], region["task_id"]) != (
                value.get("step_id"),
                value.get("task_id"),
            ):
                unavailable_work_regions.add(row.task_region_id)
            owns_current_work = row.node_id in (current_owners.get(row.task_region_id) or ())
            policy_rank = (attempt, row.kind == "worker")
            if owns_current_work and policy_rank > policy_owners.get(
                row.task_region_id, (-1, False)
            ):
                region["max_attempts"] = effective_node_max_attempts(
                    row.kind, value.get("max_attempts")
                )
                policy_owners[row.task_region_id] = policy_rank
            if owns_current_work:
                region["attempt_number"] = max(region["attempt_number"], attempt)
            region["node_states"][row.node_id] = row.state
            region["attempts"].setdefault(attempt, {"attempt_num": attempt, "outcome": None})
            authority = authorities.get(row.task_region_id)
            for record in row.output_records:
                report = record.get("value")
                record_attempt = record.get("producer_attempt_number")
                if (
                    record.get("record_kind") != "verification"
                    or not isinstance(report, dict)
                    or type(record_attempt) is not int
                    or record_attempt < 0
                ):
                    continue
                report = cast(dict[str, Any], report)
                current_report = (
                    authority is not None
                    and not authority.ambiguous
                    and authority.report_id == record.get("record_id")
                    and authority.node_id == row.node_id
                    and record.get("candidate_id")
                    in {authority.candidate_id, authority.candidate_record_id}
                )
                if current_report:
                    matched_current_reports.add(row.task_region_id)
                current_grade_report = (
                    current_report
                    and authority is not None
                    and owns_current_work
                    and authority.candidate_node_id
                    in (current_owners.get(row.task_region_id) or ())
                    and record.get("producer_work_position") == value.get("work_started_position")
                    and record_attempt == attempt
                )
                region["reports_by_attempt"].setdefault(record_attempt, []).append(
                    (current_grade_report, record)
                )
                if (
                    current_report
                    and report.get("outcome") == "failed"
                    and row.task_region_id not in authoritative_progress_regions
                ):
                    if isinstance(report.get("reason"), str):
                        region["blockers"].append(report["reason"])
                    grades = report.get("grades")
                    if isinstance(grades, list):
                        for grade in cast(list[Any], grades):
                            if isinstance(grade, dict):
                                grade = cast(dict[str, Any], grade)
                            if isinstance(grade, dict):
                                grade_value = cast(dict[str, Any], grade)
                                if isinstance(grade_value.get("reason"), str):
                                    region["blockers"].append(grade_value["reason"])
            if row.state in {"failed", "blocked", "deferred"}:
                # Modern producers deliberately separate typed classification
                # from display wording. Only untyped historical carriers use
                # the original reason-only contract.
                trigger = value.get("failure_trigger")
                exhausted = row.state == "failed" and (
                    trigger == "max_attempts_exhausted"
                    or (trigger is None and value.get("reason") == "max_attempts_exhausted")
                )
                superseded_work = not owns_current_work
                superseded_failure = (
                    superseded_work
                    or row.task_region_id in authoritative_progress_regions
                    or (
                        row.task_region_id in runnable_regions
                        and (exhausted or snapshot.task_states.get(row.task_region_id) == "pending")
                    )
                )
                if not superseded_failure:
                    if isinstance(value.get("reason"), str):
                        region["blockers"].append(value["reason"])
                    if exhausted:
                        region["disposition"] = "retry_exhausted"
        for value in progress_by_region.values():
            for report_attempt, reports in value.pop("reports_by_attempt").items():
                current = [record for is_current, record in reports if is_current]
                # Only exact current authority may fill the current local attempt.
                # Unique older local attempts remain attributable history. Colliding
                # history is unavailable here and retained in full-node detail.
                selected = (
                    current[0]
                    if len(current) == 1
                    else (
                        reports[0][1]
                        if len(reports) == 1 and report_attempt != value["attempt_number"]
                        else None
                    )
                )
                if selected is not None:
                    report = selected["value"]
                    value["attempts"][report_attempt] = {
                        "attempt_num": report_attempt,
                        "outcome": report.get("outcome"),
                    }
                    if current:
                        # A report's verifier counter is phase-local. Its exact
                        # incarnation can grade worker2 even when verifier is1.
                        value["attempts"][value["attempt_number"]] = {
                            "attempt_num": value["attempt_number"],
                            "outcome": report.get("outcome"),
                        }
                        value["grades_by_attempt"][value["attempt_number"]] = [
                            GradeRow.model_validate(grade)
                            for grade in report.get("grades", [])
                            if isinstance(grade, dict)
                        ]
            value["grades"] = value.pop("grades_by_attempt").get(value["attempt_number"], [])
            value["attempts"] = [
                value["attempts"][attempt] for attempt in sorted(value["attempts"])
            ]
        return {
            region: GraphTaskProgressValue.model_validate(value)
            for region, value in progress_by_region.items()
            if region in authorities
            and region not in unavailable_work_regions
            and current_owners.get(region) is not None
            and not authorities[region].ambiguous
            and (authorities[region].report_id is None or region in matched_current_reports)
        }


def _exhausted_unit_action(unit: dict[str, Any]) -> dict[str, Any]:
    """Present a task unit that spent its revisions as an operator action."""
    unit_id = str(unit["unit_id"])
    return {
        "task_id": str(unit.get("task_id") or unit_id),
        "step_id": str(unit.get("step_id") or unit_id),
        "node_id": str(unit.get("worker_node_id") or unit_id),
        "action_type": "task_unit_exhausted",
        "is_gate_approval": False,
        "approval_prompt": None,
        "details": {
            "unit_id": unit_id,
            "title": unit.get("title"),
            "revision": unit.get("revision"),
            "revision_budget": unit.get("revision_budget"),
            "current_candidate_id": unit.get("current_candidate_id"),
            "findings": list(cast(list[Any], unit.get("findings") or [])),
            "actions": ["extend", "accept", "cancel"],
        },
    }
