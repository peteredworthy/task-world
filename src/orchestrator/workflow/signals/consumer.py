"""Signal consumer loop for the workflow system.

Polls the events_v2 table every 100ms, dispatching signals to typed
handlers.  Concurrent across run_ids (one asyncio.Task per run_id); serial
FIFO processing within each run_id.

Delivery semantics:
  - SignalProcessed event is appended AFTER the handler returns successfully.
  - If the handler raises, no SignalProcessed is committed → signal is eligible
    for redelivery on the next startup.

This module is the single-queue signal consumer, wired into the app lifespan
in ``orchestrator.api.app``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal, Protocol

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config import RunStatus
from orchestrator.workflow.signals.runtime import RunWorkflow
from orchestrator.workflow.signals.signals import WorkflowSignal

if TYPE_CHECKING:
    from orchestrator.db import RunLifecycleProjector
    from orchestrator.graph_runtime import GraphRunLifecycleView
    from orchestrator.workflow.service import WorkflowService

logger = logging.getLogger(__name__)

_GRAPH_CRASH_PAUSE_ATTEMPTS = 3
_GRAPH_LIVENESS_RECONCILE_INTERVAL_SECONDS = 30.0
_GRAPH_LIVENESS_RECONCILE_BATCH_SIZE = 100
_GRAPH_LIVENESS_REARM_ATTEMPTS = 3
_GRAPH_STAGED_SUBMISSION_DEADLINE_SECONDS = 300.0


class _LivenessClock(Protocol):
    def now(self) -> datetime: ...


class _SystemLivenessClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class GraphLifecycleQuiescenceError(RuntimeError):
    """Raised when a graph run cannot prove all execution ownership is gone."""


def _parse_utc_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def runtime_observation_progress_facts(
    execution_id: str,
    payload: dict[str, Any],
) -> list[object]:
    """Return stable observation facts; observation time is not work progress."""
    return [
        execution_id,
        payload.get("runner_type"),
        payload.get("state"),
        payload.get("pid"),
        payload.get("reason"),
    ]


async def latest_runtime_observations(
    session: AsyncSession,
    run_id: str,
    execution_ids: set[str],
) -> dict[str, dict[str, Any]]:
    """Read one latest observation per requested execution, regardless of global volume."""
    if not execution_ids:
        return {}

    from orchestrator.db import EventV2Model
    from sqlalchemy import func

    execution_id_expression = func.json_extract(EventV2Model.payload, "$.execution_id")
    latest_positions = (
        select(
            EventV2Model.position.label("position"),
            func.row_number()
            .over(
                partition_by=execution_id_expression,
                order_by=EventV2Model.position.desc(),
            )
            .label("observation_rank"),
        )
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "graph_runner_runtime_observed",
            execution_id_expression.in_(execution_ids),
        )
        .subquery()
    )
    rows = await session.scalars(
        select(EventV2Model)
        .join(latest_positions, EventV2Model.position == latest_positions.c.position)
        .where(latest_positions.c.observation_rank == 1)
        .order_by(EventV2Model.position.desc())
    )
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        payload = json.loads(row.payload)
        execution_id = payload.get("execution_id")
        if isinstance(execution_id, str):
            latest[execution_id] = payload
    return latest


class GraphDriverOwnership(BaseModel):
    """Bounded public readback for one consumer-owned graph driver."""

    model_config = {"frozen": True}

    run_id: str
    owned: bool
    generation: int = Field(ge=0)
    task_state: Literal["absent", "running", "finished", "cancelled"]
    reconciliation_attempts: int = Field(ge=0)


class GraphLivenessReconciliation(BaseModel):
    """Result of one bounded graph-driver ownership reconciliation page."""

    model_config = {"frozen": True}

    scanned: int = Field(ge=0)
    graph_runs: int = Field(ge=0)
    already_owned: int = Field(ge=0)
    rearmed_run_ids: tuple[str, ...] = ()
    pause_enqueued_run_ids: tuple[str, ...] = ()
    failed_run_ids: tuple[str, ...] = ()
    next_cursor: str | None = None


class _GraphRuntimeStall(BaseModel):
    model_config = {"frozen": True}

    action: Literal[
        "stalled_submission_rearmed",
        "expired_runtime_lease_rearmed",
        "runner_runtime_missing_rearmed",
        "execution_budget_exhausted_rearmed",
    ]
    execution_id: str | None
    deadline_at: datetime | None
    root_error: str
    confirmed_process_exit: bool = False


def pending_signal_runs(
    enqueued_rows: list[tuple[str, int]],
    processed_positions: set[int],
) -> tuple[list[str], int]:
    """Return run_ids with unprocessed signals and the next scan watermark.

    ``enqueued_rows`` are ``(run_id, position)`` pairs in position order. The
    watermark is the lowest unprocessed position, or one past the newest
    enqueued position when every signal has been processed.
    """
    pending_run_ids: list[str] = []
    seen: set[str] = set()
    lowest_pending: int | None = None
    for run_id, position in enqueued_rows:
        if position in processed_positions:
            continue
        if lowest_pending is None:
            lowest_pending = position
        if run_id not in seen:
            pending_run_ids.append(run_id)
            seen.add(run_id)
    if lowest_pending is not None:
        return pending_run_ids, lowest_pending
    return pending_run_ids, enqueued_rows[-1][1] + 1 if enqueued_rows else 0


class SignalConsumer:
    """Consumer loop for the events_v2 signal queue.

    Parameters
    ----------
    session_factory:
        Async SQLAlchemy session factory.
    create_service:
        Async callable ``(session) -> WorkflowService`` — same pattern used
        throughout the executor.
    poll_interval:
        Seconds between poll ticks (default 0.1 s = 100 ms).
    workflow_runner:
        Optional async callable that is awaited for each new RunWorkflow
        after RUN_START / RESUME.  When None, workflows are created and
        registered but not started (useful in Phase 2 unit tests).
    workflow_preparer:
        Optional async callable that prepares required run resources before
        RUN_START / RESUME transitions the run to ACTIVE.
    projector:
        Optional RunLifecycleProjector; a new one is created if not provided.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        create_service: Callable[..., Awaitable[WorkflowService]],
        *,
        poll_interval: float = 0.1,
        workflow_runner: Callable[[RunWorkflow], Awaitable[None]] | None = None,
        graph_runner: Callable[[str], Awaitable[None]] | None = None,
        graph_execution_quiescence_preparer: Callable[[str, bool, bool], None] | None = None,
        graph_execution_quiescer: Callable[[str, bool, bool], Awaitable[None]] | None = None,
        graph_safe_effect_drainer: Callable[[str, str, bool], Awaitable[None]] | None = None,
        graph_owner_checker: Callable[[str], bool] | None = None,
        graph_lifecycle_view_reader: Callable[[str], Awaitable[GraphRunLifecycleView]]
        | None = None,
        workflow_preparer: Callable[[str, dict[str, Any] | None], Awaitable[bool]] | None = None,
        graph_resume_preposition_barrier: Callable[[str, int], Awaitable[None]] | None = None,
        graph_resume_acceptance_barrier: Callable[[str, int], Awaitable[None]] | None = None,
        projector: RunLifecycleProjector | None = None,
        journal_max_bytes: int = 64 * 1024 * 1024,
        graph_reconcile_interval: float = _GRAPH_LIVENESS_RECONCILE_INTERVAL_SECONDS,
        graph_reconcile_batch_size: int = _GRAPH_LIVENESS_RECONCILE_BATCH_SIZE,
        graph_reconcile_max_attempts: int = _GRAPH_LIVENESS_REARM_ATTEMPTS,
        graph_staged_submission_deadline: float = _GRAPH_STAGED_SUBMISSION_DEADLINE_SECONDS,
        liveness_clock: _LivenessClock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._create_service = create_service
        self._poll_interval = poll_interval
        # Lowest signal_enqueued position that may still be unprocessed. Each
        # poll reads only rows at or above it instead of the whole history.
        self._pending_signal_watermark = 0
        self._workflow_runner = workflow_runner
        self._graph_runner = graph_runner
        self._graph_execution_quiescence_preparer = graph_execution_quiescence_preparer
        self._graph_execution_quiescer = graph_execution_quiescer
        self._graph_safe_effect_drainer = graph_safe_effect_drainer
        self._graph_owner_checker = graph_owner_checker
        self._graph_lifecycle_view_reader = graph_lifecycle_view_reader
        self._workflow_preparer = workflow_preparer
        self._graph_resume_preposition_barrier = graph_resume_preposition_barrier
        self._graph_resume_acceptance_barrier = graph_resume_acceptance_barrier
        if projector is None:
            from orchestrator.db import RunLifecycleProjector

            projector = RunLifecycleProjector()
        self._projector = projector
        self._journal_max_bytes = journal_max_bytes
        if graph_reconcile_interval <= 0:
            raise ValueError("graph_reconcile_interval must be positive")
        if graph_reconcile_batch_size < 1:
            raise ValueError("graph_reconcile_batch_size must be positive")
        if graph_reconcile_max_attempts < 1:
            raise ValueError("graph_reconcile_max_attempts must be positive")
        if graph_staged_submission_deadline <= 0:
            raise ValueError("graph_staged_submission_deadline must be positive")
        self._graph_reconcile_interval = graph_reconcile_interval
        self._graph_reconcile_batch_size = graph_reconcile_batch_size
        self._graph_reconcile_max_attempts = graph_reconcile_max_attempts
        self._graph_staged_submission_deadline = graph_staged_submission_deadline
        self._liveness_clock = liveness_clock or _SystemLivenessClock()

        # RunWorkflow instances owned by this consumer (keyed by run_id)
        self._active_workflows: dict[str, RunWorkflow] = {}
        self._active_graph_runs: set[str] = set()
        # A graph run has an owned task as well as a membership marker.  The
        # task is required to fence pause/cancel against a live driver before a
        # later resume can transfer ownership to a new driver.
        self._graph_driver_tasks: dict[str, asyncio.Task[None]] = {}
        self._graph_driver_generations: dict[str, int] = {}
        self._graph_admission_blocked: set[str] = set()
        self._graph_quiescence_locks: dict[str, asyncio.Lock] = {}
        self._graph_reconcile_after_run_id: str | None = None
        # ``stop()`` marks the graph drivers it owns before cancelling them so
        # their cancellation handler can durably record a recoverable shutdown
        # pause instead of silently dropping an ACTIVE row with a live lease.
        self._server_shutdown_graph_runs: set[str] = set()
        # Per-run signal-processing tasks
        self._run_tasks: dict[str, asyncio.Task[None]] = {}

        self._stop_event = asyncio.Event()
        self._poll_task: asyncio.Task[None] | None = None
        self._graph_reconcile_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the consumer: rebuild projector, redeliver crashed signals, begin polling."""
        await self._rebuild_projector()
        await self._redeliver_on_startup()
        await self._retry_blocked_graph_obligations_once()
        self._poll_task = asyncio.create_task(self._poll_loop())
        if self._graph_runner is not None:
            self._graph_reconcile_task = asyncio.create_task(self._graph_reconcile_loop())

    async def stop(self) -> None:
        """Stop the consumer gracefully."""
        self._stop_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
        if self._graph_reconcile_task is not None:
            self._graph_reconcile_task.cancel()
            try:
                await self._graph_reconcile_task
            except asyncio.CancelledError:
                pass
        for run_id in tuple(self._graph_driver_tasks):
            # Shutdown is a lifecycle transition, not merely cancellation of
            # the outer driver task.  Fence new admission, cancel the exact
            # runner-owned task, drain its durable recovery effects, and prove
            # that no owner or active lease remains before exposing PAUSED.
            await self._quiesce_graph_lifecycle(
                run_id,
                reason="server_shutdown",
                runner_loss=True,
                retry_after_recovery=True,
            )
            from orchestrator.workflow.graph_driver import apply_graph_server_shutdown_pause

            await apply_graph_server_shutdown_pause(
                self._session_factory,
                self._create_service,
                run_id,
                journal_max_bytes=self._journal_max_bytes,
            )

    async def _graph_reconcile_loop(self) -> None:
        """Periodically recover graph rows that lost their in-process driver."""
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._stop_event.wait()),
                    timeout=self._graph_reconcile_interval,
                )
                return
            except asyncio.TimeoutError:
                pass
            try:
                await self.reconcile_graph_liveness_once()
                await self._retry_blocked_graph_obligations_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("SignalConsumer: graph liveness reconciliation failed")

    async def _retry_blocked_graph_obligations_once(self) -> None:
        """Retry blocked graph physical obligations at startup and bounded intervals."""
        from orchestrator.graph_runtime import (
            GraphLifecycleSignalAcceptor,
            pending_graph_lifecycle_run_ids,
        )

        async with self._session_factory() as session:
            run_ids = await pending_graph_lifecycle_run_ids(session, include_blocked=True)
        for run_id in run_ids:
            active_task = self._run_tasks.get(run_id)
            if active_task is not None and not active_task.done():
                continue
            async with self._session_factory() as session:
                obligations = await GraphLifecycleSignalAcceptor().pending(session, run_id)
            for obligation in obligations:
                if obligation.status != "blocked":
                    continue
                if not await self._apply_graph_obligation(run_id, obligation.obligation_id):
                    break

    async def reconcile_graph_liveness_once(self) -> GraphLivenessReconciliation:
        """Reconcile canonical-active graphs against driver ownership.

        A graph driver is responsible for converting expired leases and staged
        submissions into durable recovery outcomes when it is re-entered.  This
        scan supplies the independent runtime trigger for that recovery.  A
        driver that repeatedly disappears without recording any lifecycle
        disposition is stopped through the ordinary signal queue, keeping the
        HTTP/executor boundary single-writer invariant intact.
        """
        from orchestrator.db import GraphLivenessRecord, RunRepository
        from orchestrator.graph_runtime import read_graph_lifecycle_view

        async with self._session_factory() as session:
            records = await RunRepository(session).list_graph_liveness_records(
                after_run_id=self._graph_reconcile_after_run_id,
                limit=self._graph_reconcile_batch_size,
            )
        if not records and self._graph_reconcile_after_run_id is not None:
            self._graph_reconcile_after_run_id = None
            async with self._session_factory() as session:
                records = await RunRepository(session).list_graph_liveness_records(
                    limit=self._graph_reconcile_batch_size,
                )

        self._graph_reconcile_after_run_id = (
            records[-1].id if len(records) == self._graph_reconcile_batch_size else None
        )
        graph_runs: list[GraphLivenessRecord] = []
        async with self._session_factory() as session:
            for record in records:
                view = await read_graph_lifecycle_view(session, record.id)
                if view.run_state == "active" and view.status == "active":
                    graph_runs.append(record)
        already_owned = 0
        rearmed: list[str] = []
        pause_enqueued: list[str] = []
        failed: list[str] = []

        for record in graph_runs:
            ownership = self.graph_driver_ownership(record.id)
            try:
                observation, progress_changed, runtime_stall = await self._observe_graph_runtime(
                    record.id, ownership
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                failed.append(record.id)
                logger.exception(
                    "SignalConsumer: could not persist graph liveness observation for %s",
                    record.id,
                )
                continue

            attempts = 0 if progress_changed else observation.no_progress_attempts
            if (
                runtime_stall is not None
                and runtime_stall.action == "execution_budget_exhausted_rearmed"
                and not await self._record_execution_budget_exhaustion(
                    record.id,
                    runtime_stall.execution_id,
                )
            ):
                # A concurrent completion/recovery changed this attempt after
                # observation. Re-read it on the next bounded reconciliation
                # pass before transferring ownership.
                failed.append(record.id)
                continue
            if ownership.owned and runtime_stall is None:
                already_owned += 1
                continue

            if ownership.owned and runtime_stall is not None:
                try:
                    await self._quiesce_graph_lifecycle(
                        record.id,
                        reason=runtime_stall.root_error,
                        runner_loss=runtime_stall.confirmed_process_exit,
                    )
                except GraphLifecycleQuiescenceError:
                    failed.append(record.id)
                    logger.exception(
                        "SignalConsumer: graph liveness could not quiesce %s",
                        record.id,
                    )
                    continue
                ownership = self.graph_driver_ownership(record.id)

            if attempts < self._graph_reconcile_max_attempts:
                self._graph_admission_blocked.discard(record.id)
                if await self.arm_graph_run(record.id):
                    attempts += 1
                    await self._set_graph_reconcile_action(
                        observation,
                        ownership=self.graph_driver_ownership(record.id),
                        attempts=attempts,
                        action=(
                            runtime_stall.action
                            if runtime_stall is not None
                            else "missing_driver_rearmed"
                        ),
                        root_error=(
                            runtime_stall.root_error if runtime_stall is not None else None
                        ),
                    )
                    rearmed.append(record.id)
                    logger.warning(
                        "SignalConsumer: graph liveness re-armed ACTIVE run %s "
                        "without an owned driver (attempt %d/%d)",
                        record.id,
                        attempts,
                        self._graph_reconcile_max_attempts,
                    )
                else:
                    failed.append(record.id)
                continue

            error_detail = (
                "Graph run remained active without an owned driver after "
                f"{attempts} bounded reconciliation attempts; the last driver "
                "ended without a durable lifecycle disposition."
            )
            try:
                async with self._session_factory() as session:
                    service = await self._create_service(session)
                    await service.pause_run(
                        record.id,
                        reason="graph_driver_liveness_exhausted",
                        error_detail=error_detail,
                    )
                pause_enqueued.append(record.id)
                await self._set_graph_reconcile_action(
                    observation,
                    ownership=ownership,
                    attempts=attempts,
                    action="pause_enqueued",
                    root_error=error_detail,
                )
                logger.error(
                    "SignalConsumer: graph liveness exhausted for %s; PAUSE enqueued",
                    record.id,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                failed.append(record.id)
                logger.exception(
                    "SignalConsumer: failed to enqueue graph liveness pause for %s",
                    record.id,
                )

        return GraphLivenessReconciliation(
            scanned=len(records),
            graph_runs=len(graph_runs),
            already_owned=already_owned,
            rearmed_run_ids=tuple(rearmed),
            pause_enqueued_run_ids=tuple(pause_enqueued),
            failed_run_ids=tuple(failed),
            next_cursor=self._graph_reconcile_after_run_id,
        )

    async def _observe_graph_runtime(
        self,
        run_id: str,
        ownership: GraphDriverOwnership,
    ) -> tuple[Any, bool, _GraphRuntimeStall | None]:
        """Persist bounded semantic progress and return stall/retry facts."""
        from orchestrator.db import (
            GraphRuntimeSupervisionRecord,
            GraphRuntimeSupervisionRepository,
        )
        from orchestrator.graph import (
            attempt_supervision_deadline,
            attempt_supervision_deadline_expired,
            earliest_overdue_execution_id,
            execution_attempts_view,
            leases_view,
        )
        from orchestrator.graph_runtime import GraphEventStore

        now = self._liveness_clock.now()
        async with self._session_factory() as session:
            store = GraphEventStore(session)
            checkpoint = await store.read_current_projection_view(run_id)
            attempts = (
                execution_attempts_view(checkpoint.projection) if checkpoint is not None else {}
            )
            leases = leases_view(checkpoint.projection) if checkpoint is not None else {}
            relevant_execution_ids = {
                lease.execution_id
                for lease in leases.values()
                if lease.state == "active" and isinstance(lease.execution_id, str)
            }
            latest_runtime_by_execution = await latest_runtime_observations(
                session,
                run_id,
                relevant_execution_ids,
            )
            semantic_facts = {
                "run_state": (
                    checkpoint.projection.lifecycle.run_state if checkpoint is not None else None
                ),
                "attempts": [
                    [execution_id, value.state, value.completion_disposition, value.recovery_id]
                    for execution_id, value in sorted(attempts.items())
                ],
                "leases": [
                    [lease_id, value.state, value.generation, value.execution_id]
                    for lease_id, value in sorted(leases.items())
                ],
                "runner_runtime": [
                    runtime_observation_progress_facts(execution_id, payload)
                    for execution_id, payload in sorted(latest_runtime_by_execution.items())
                ],
            }
            progress_fingerprint = hashlib.sha256(
                json.dumps(semantic_facts, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            existing = await GraphRuntimeSupervisionRepository(session).get(run_id)
            progress_changed = (
                existing is None or existing.progress_fingerprint != progress_fingerprint
            )

            staged_deadlines = {
                value.execution_id: deadline
                for value in attempts.values()
                if value.state == "submission_staged"
                and (
                    deadline := attempt_supervision_deadline(
                        value,
                        staged_watchdog_fallback_seconds=self._graph_staged_submission_deadline,
                    )
                )
                is not None
            }
            overdue_staged_execution_id = earliest_overdue_execution_id(
                staged_deadlines,
                now,
            )
            overdue_staged = (
                attempts.get(overdue_staged_execution_id)
                if overdue_staged_execution_id is not None
                else None
            )
            overdue_execution = min(
                (
                    value
                    for value in attempts.values()
                    if value.state == "baseline_captured"
                    and attempt_supervision_deadline_expired(value, now)
                ),
                key=lambda value: value.execution_deadline_at or datetime.max.replace(tzinfo=UTC),
                default=None,
            )
            witnessed = sum(value.state == "completion_witnessed" for value in attempts.values())
            finalized = sum(value.state == "finalized" for value in attempts.values())
            disposition_counts: dict[str, int] = {}
            for value in attempts.values():
                if value.completion_disposition is not None:
                    disposition_counts[value.completion_disposition] = (
                        disposition_counts.get(value.completion_disposition, 0) + 1
                    )
            active_leases = [lease for lease in leases.values() if lease.state == "active"]
            expired_active_leases = [
                lease
                for lease in active_leases
                if lease.expires_at is not None and _parse_utc_timestamp(lease.expires_at) <= now
            ]
            missing_runtime_states = {
                "invalid_metadata",
                "unreported",
                "never_started",
                "missing",
            }
            missing_runtime_lease = next(
                (
                    lease
                    for lease in active_leases
                    if isinstance(lease.execution_id, str)
                    and latest_runtime_by_execution.get(lease.execution_id, {}).get("state")
                    in missing_runtime_states
                ),
                None,
            )
            expired_lease = min(
                expired_active_leases,
                key=lambda lease: _parse_utc_timestamp(lease.expires_at or now.isoformat()),
                default=None,
            )
            missing_runtime_deadline = (
                _parse_utc_timestamp(missing_runtime_lease.expires_at)
                if missing_runtime_lease is not None
                and missing_runtime_lease.expires_at is not None
                else None
            )
            stalled_execution_id = (
                overdue_staged.execution_id
                if overdue_staged is not None
                else overdue_execution.execution_id
                if overdue_execution is not None
                else missing_runtime_lease.execution_id
                if missing_runtime_lease is not None
                else expired_lease.execution_id
                if expired_lease is not None
                else None
            )
            staged_deadline = (
                attempt_supervision_deadline(
                    overdue_staged,
                    staged_watchdog_fallback_seconds=self._graph_staged_submission_deadline,
                )
                if overdue_staged is not None
                else None
            )
            expired_deadline = (
                _parse_utc_timestamp(expired_lease.expires_at)
                if expired_lease is not None and expired_lease.expires_at is not None
                else None
            )
            execution_deadline = (
                overdue_execution.execution_deadline_at if overdue_execution is not None else None
            )
            stall_deadline = (
                staged_deadline
                if overdue_staged is not None
                else execution_deadline
                if overdue_execution is not None
                else missing_runtime_deadline
                if missing_runtime_lease is not None
                else expired_deadline
            )
            runtime_stall: _GraphRuntimeStall | None = None
            if overdue_staged is not None and staged_deadline is not None:
                runtime_stall = _GraphRuntimeStall(
                    action="stalled_submission_rearmed",
                    execution_id=overdue_staged.execution_id,
                    deadline_at=staged_deadline,
                    root_error=(
                        "runner submission remained staged without a completion witness "
                        f"through {staged_deadline.isoformat()}"
                    ),
                )
            elif overdue_execution is not None and execution_deadline is not None:
                runtime_stall = _GraphRuntimeStall(
                    action="execution_budget_exhausted_rearmed",
                    execution_id=overdue_execution.execution_id,
                    deadline_at=execution_deadline,
                    root_error=(
                        "runner execution exceeded its canonical pre-submit budget through "
                        f"{execution_deadline.isoformat()}"
                    ),
                )
            elif missing_runtime_lease is not None:
                runtime_payload = latest_runtime_by_execution.get(
                    missing_runtime_lease.execution_id or "", {}
                )
                detail = runtime_payload.get("root_error") or runtime_payload.get("reason")
                runtime_stall = _GraphRuntimeStall(
                    action="runner_runtime_missing_rearmed",
                    execution_id=missing_runtime_lease.execution_id,
                    deadline_at=missing_runtime_deadline,
                    root_error=(
                        str(detail)[:1_000]
                        if detail
                        else "the verified runner process identity is missing"
                    ),
                    confirmed_process_exit=runtime_payload.get("state")
                    in {"non_process_exited", "exited", "process_tree_quiesced"},
                )
            elif expired_lease is not None:
                runtime_stall = _GraphRuntimeStall(
                    action="expired_runtime_lease_rearmed",
                    execution_id=expired_lease.execution_id,
                    deadline_at=expired_deadline,
                    root_error=(
                        "active runner lease expired without a current executor heartbeat "
                        f"at {expired_deadline.isoformat() if expired_deadline else 'unknown'}"
                    ),
                )
            no_progress_attempts = (
                (
                    0
                    if progress_changed or (checkpoint is not None and checkpoint.terminal)
                    else existing.no_progress_attempts
                )
                if existing is not None
                else 0
            )
            record = GraphRuntimeSupervisionRecord(
                run_id=run_id,
                observed_position=checkpoint.position if checkpoint is not None else 0,
                progress_fingerprint=progress_fingerprint,
                last_progress_at=(
                    now if progress_changed or existing is None else existing.last_progress_at
                ),
                last_reconciled_at=now,
                no_progress_attempts=no_progress_attempts,
                driver_generation=ownership.generation,
                driver_state=ownership.task_state,
                last_action="progress_observed" if progress_changed else "observed",
                stalled_execution_id=stalled_execution_id,
                stall_deadline_at=stall_deadline,
                staged_count=sum(value.state == "submission_staged" for value in attempts.values()),
                witnessed_count=witnessed,
                finalized_count=finalized,
                active_lease_count=len(active_leases),
                expired_lease_count=len(expired_active_leases),
                disposition_counts=disposition_counts,
                root_error=None,
            )
            repository = GraphRuntimeSupervisionRepository(session)
            await repository.put(record)
            await session.commit()
        return record, progress_changed, runtime_stall

    async def _record_execution_budget_exhaustion(
        self,
        run_id: str,
        execution_id: str | None,
    ) -> bool:
        """Persist the existing typed budget fact before lifecycle recovery."""
        if execution_id is None:
            return False
        from orchestrator.graph import execution_attempts_view
        from orchestrator.graph_runtime import GraphController, GraphEventStore
        from orchestrator.workflow.graph_driver import UuidIdGenerator
        from orchestrator.graph_runtime import StaleProjectionError

        async with self._session_factory() as session:
            checkpoint = await GraphEventStore(session).read_current_projection_view(run_id)
        if checkpoint is None:
            return False
        attempt = execution_attempts_view(checkpoint.projection).get(execution_id)
        if attempt is None:
            return False
        if attempt.execution_budget_exhausted_at is not None:
            return True
        deadline = attempt.execution_deadline_at
        if deadline is None or attempt.state != "baseline_captured":
            return False

        controller = GraphController(
            self._session_factory,
            self._liveness_clock,
            UuidIdGenerator(),
            auto_dispatch=False,
            journal_max_bytes=self._journal_max_bytes,
        )
        payload: dict[str, object] = {
            "execution_id": attempt.execution_id,
            "node_id": attempt.node_id,
            "lease_id": attempt.lease_id,
            "lease_generation": attempt.lease_generation,
            "deadline_at": deadline,
        }
        for _attempt in range(4):
            position = await controller.current_position(run_id)
            try:
                result = await controller.handle_command(
                    run_id,
                    position,
                    "record_execution_budget_exhaustion",
                    payload,
                )
            except StaleProjectionError:
                continue
            if any(
                event.event_type == "runner_execution_budget_exhausted" for event in result.events
            ):
                return True
            if not any(event.event_type == "command_rejected" for event in result.events):
                # Exact duplicate: the canonical reducer already holds the
                # same exhaustion fact.
                latest = execution_attempts_view(await controller.read_projection(run_id)).get(
                    execution_id
                )
                return latest is not None and latest.execution_budget_exhausted_at is not None
            return False
        return False

    async def _set_graph_reconcile_action(
        self,
        observation: Any,
        *,
        ownership: GraphDriverOwnership,
        attempts: int,
        action: str,
        root_error: str | None = None,
    ) -> None:
        from dataclasses import replace

        from orchestrator.db import (
            GraphRuntimeSupervisionRepository,
            commit_with_event_outbox,
            create_wired_event_store_v2,
        )
        from orchestrator.workflow import GraphRuntimeReconciled

        updated = replace(
            observation,
            last_reconciled_at=self._liveness_clock.now(),
            no_progress_attempts=attempts,
            driver_generation=ownership.generation,
            driver_state=ownership.task_state,
            last_action=action,
            root_error=root_error,
        )
        async with self._session_factory() as session:
            event = GraphRuntimeReconciled(
                timestamp=updated.last_reconciled_at,
                run_id=updated.run_id,
                graph_position=updated.observed_position,
                progress_fingerprint=updated.progress_fingerprint,
                no_progress_attempts=updated.no_progress_attempts,
                driver_generation=updated.driver_generation,
                driver_state=updated.driver_state,
                action=updated.last_action,
                stalled_execution_id=updated.stalled_execution_id,
                stall_deadline_at=updated.stall_deadline_at,
                staged_count=updated.staged_count,
                witnessed_count=updated.witnessed_count,
                finalized_count=updated.finalized_count,
                active_lease_count=updated.active_lease_count,
                expired_lease_count=updated.expired_lease_count,
                disposition_counts=updated.disposition_counts,
                root_error=updated.root_error,
            )
            await create_wired_event_store_v2(
                session, journal_max_bytes=self._journal_max_bytes
            ).append(event)
            await GraphRuntimeSupervisionRepository(session).put(updated)
            await commit_with_event_outbox(session)

    # ------------------------------------------------------------------
    # Projector rebuild
    # ------------------------------------------------------------------

    async def _rebuild_projector(self) -> None:
        """Rebuild the RunLifecycleProjector from persisted RunStatusChanged events."""
        from orchestrator.db import EventV2Model
        from orchestrator.workflow import RunStatusChanged

        async with self._session_factory() as session:
            result = await session.execute(
                select(EventV2Model)
                .where(EventV2Model.event_type == "run_status_changed")
                .order_by(EventV2Model.position)
            )
            rows = list(result.scalars())

        events: list[RunStatusChanged] = []
        for row in rows:
            try:
                data = json.loads(row.payload)
                event = RunStatusChanged.model_validate(data)
                events.append(event)
            except Exception:
                pass

        await self._projector.rebuild(events, session=None)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Poll loop
    # ------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        """Main poll loop — runs every _poll_interval until stopped."""
        while not self._stop_event.is_set():
            try:
                await self._tick()
            except Exception:
                logger.exception("SignalConsumer: error in poll tick")

            # Sleep for the poll interval, but exit immediately if stopped.
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._stop_event.wait()),
                    timeout=self._poll_interval,
                )
                break  # stop_event fired
            except asyncio.TimeoutError:
                pass  # normal — continue polling

    async def _tick(self) -> None:
        """One poll cycle: find run_ids with pending signals, ensure tasks exist."""
        run_ids = await self._find_pending_run_ids()
        for run_id in run_ids:
            existing = self._run_tasks.get(run_id)
            if existing is None or existing.done():
                self._run_tasks[run_id] = asyncio.create_task(self._process_run(run_id))

    async def _find_pending_run_ids(self) -> list[str]:
        """Return distinct run_ids that have unhandled SignalEnqueued events in events_v2."""
        from orchestrator.db import EventV2Model
        from orchestrator.graph_runtime import pending_graph_lifecycle_run_ids

        watermark = self._pending_signal_watermark
        async with self._session_factory() as session:
            result = await session.execute(
                select(EventV2Model.aggregate_id, EventV2Model.position)
                .where(
                    EventV2Model.event_type == "signal_enqueued",
                    EventV2Model.position >= watermark,
                )
                .order_by(EventV2Model.position)
            )
            enqueued_rows = [(str(run_id), int(position)) for run_id, position in result.all()]
            obligation_run_ids = await pending_graph_lifecycle_run_ids(session)
            if not enqueued_rows:
                return obligation_run_ids
            # A signal_processed event is always appended after the signal it
            # processes, so only rows above the watermark can matter.
            result2 = await session.execute(
                select(EventV2Model.payload).where(
                    EventV2Model.event_type == "signal_processed",
                    EventV2Model.position > watermark,
                )
            )
            processed_payloads = list(result2.scalars())

        processed_positions: set[int] = set()
        for p in processed_payloads:
            try:
                data = json.loads(p)
                pos = data.get("enqueued_position")
                if isinstance(pos, int):
                    processed_positions.add(pos)
            except (json.JSONDecodeError, AttributeError):
                pass

        pending_run_ids, self._pending_signal_watermark = pending_signal_runs(
            enqueued_rows, processed_positions
        )
        return list(dict.fromkeys([*pending_run_ids, *obligation_run_ids]))

    # ------------------------------------------------------------------
    # Per-run serial processing
    # ------------------------------------------------------------------

    async def _process_run(self, run_id: str) -> None:
        """Drain all pending signals for *run_id* serially in FIFO (position) order."""
        if not await self._apply_pending_graph_obligations(run_id):
            return
        while True:
            signal_data = await self._fetch_next_event_signal(run_id)
            if signal_data is None:
                break
            if not await self._dispatch_event_signal(run_id, signal_data):
                break

    async def _apply_pending_graph_obligations(self, run_id: str) -> bool:
        from orchestrator.graph_runtime import GraphLifecycleSignalAcceptor

        async with self._session_factory() as session:
            obligations = await GraphLifecycleSignalAcceptor().pending(session, run_id)
        for obligation in obligations:
            if obligation.status != "pending":
                continue
            if not await self._apply_graph_obligation(run_id, obligation.obligation_id):
                return False
        return True

    async def _apply_graph_obligation(self, run_id: str, obligation_id: str) -> bool:
        """Drive an accepted graph obligation after its acknowledgement commits."""
        from orchestrator.db import commit_with_event_outbox
        from orchestrator.graph_runtime import GraphLifecycleSignalAcceptor

        async with self._session_factory() as session:
            obligations = await GraphLifecycleSignalAcceptor().pending(session, run_id)
            obligation = next(
                (item for item in obligations if item.obligation_id == obligation_id), None
            )
            if obligation is None or obligation.status == "applied":
                return True
            signal_type = WorkflowSignal(obligation.signal_type)
            payload = obligation.payload
            signal_position = obligation.enqueued_position
        try:
            if signal_type == WorkflowSignal.RUN_START:
                from orchestrator.graph_runtime import read_graph_lifecycle_view

                async with self._session_factory() as session:
                    before = await read_graph_lifecycle_view(session, run_id)
                if (
                    before.run_state in {None, "draft", "queued"}
                    and self.graph_driver_ownership(run_id).owned
                ):
                    # Driver delivery is still in flight. Preserve the
                    # obligation until a canonical graph transition lands.
                    return True
                if before.run_state not in {None, "draft", "queued"}:
                    async with self._session_factory() as session:
                        await GraphLifecycleSignalAcceptor().mark_applied(session, obligation_id)
                        await commit_with_event_outbox(session)
                    return True
            async with self._session_factory() as session:
                service = await self._create_service(session)
                await self._handle_signal(
                    run_id,
                    signal_type,
                    payload,
                    session,
                    service,
                    signal_position=signal_position,
                )
            if signal_type == WorkflowSignal.RUN_START:
                from orchestrator.graph_runtime import read_graph_lifecycle_view

                async with self._session_factory() as session:
                    after = await read_graph_lifecycle_view(session, run_id)
                if after.run_state in {None, "draft", "queued"}:
                    if self.graph_driver_ownership(run_id).owned:
                        return True
                    raise GraphLifecycleQuiescenceError(
                        "graph start driver exited before canonical activation"
                    )
            async with self._session_factory() as session:
                await GraphLifecycleSignalAcceptor().mark_applied(session, obligation_id)
                await commit_with_event_outbox(session)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("SignalConsumer: graph lifecycle obligation %s blocked", obligation_id)
            async with self._session_factory() as session:
                await GraphLifecycleSignalAcceptor().mark_blocked(session, obligation_id, str(exc))
                await commit_with_event_outbox(session)
            return False

    async def _fetch_next_event_signal(
        self, run_id: str
    ) -> tuple[int, WorkflowSignal, dict[str, Any] | None] | None:
        """Return (enqueued_position, signal_type, payload) for the next unprocessed signal."""
        from orchestrator.db import EventV2Model

        async with self._session_factory() as session:
            result = await session.execute(
                select(EventV2Model.position, EventV2Model.payload)
                .where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "signal_enqueued",
                )
                .order_by(EventV2Model.position)
            )
            enqueued_rows = list(result.all())

            if not enqueued_rows:
                return None

            result2 = await session.execute(
                select(EventV2Model.payload).where(
                    EventV2Model.aggregate_id == run_id,
                    EventV2Model.event_type == "signal_processed",
                )
            )
            processed_payloads = list(result2.scalars())

        processed_positions: set[int] = set()
        for p in processed_payloads:
            try:
                data = json.loads(p)
                pos = data.get("enqueued_position")
                if isinstance(pos, int):
                    processed_positions.add(pos)
            except (json.JSONDecodeError, AttributeError):
                pass

        for position, payload_str in enqueued_rows:
            if position in processed_positions:
                continue
            try:
                payload_data = json.loads(payload_str)
                raw_type = payload_data.get("signal_type", "")
                signal_type = WorkflowSignal(raw_type)
                payload: dict[str, Any] | None = payload_data.get("payload")
                return position, signal_type, payload
            except (ValueError, KeyError):
                continue

        return None

    # ------------------------------------------------------------------
    # Signal dispatch
    # ------------------------------------------------------------------

    async def _dispatch_event_signal(
        self,
        run_id: str,
        signal_data: tuple[int, WorkflowSignal, dict[str, Any] | None],
    ) -> bool:
        """Accept graph intent atomically; acknowledge legacy handlers on success.

        Graph lifecycle acceptance appends a durable obligation and
        SignalProcessed in one transaction before physical work. Legacy
        handlers retain their existing idempotent status writes, some of which
        commit before this method appends SignalProcessed. A crash in that
        legacy window redelivers the signal to its status guard.
        """
        from orchestrator.db import (
            commit_with_event_outbox,
            create_wired_event_store_v2,
            rollback_with_event_outbox,
        )
        from orchestrator.workflow import SignalProcessed

        from orchestrator.state.errors import RunNotFoundError
        from orchestrator.workflow import InvalidTransitionError, RetiredAgentRunnerError

        enqueued_position, signal_type, payload = signal_data

        async with self._session_factory() as session:
            service = await self._create_service(session)
            try:
                run = await service.get_run(run_id)
            except RunNotFoundError:
                # A deleted run can leave an enqueued signal behind. Acknowledge
                # that stale delivery so it cannot spin on every poll.
                await create_wired_event_store_v2(session).append(
                    [
                        SignalProcessed(
                            run_id=run_id,
                            event_type="signal_processed",
                            enqueued_position=enqueued_position,
                        )
                    ]
                )
                await commit_with_event_outbox(session)
                return True
            if getattr(run, "execution_mode", "legacy") == "graph" and signal_type in {
                WorkflowSignal.RUN_START,
                WorkflowSignal.RESUME,
                WorkflowSignal.PAUSE,
                WorkflowSignal.CANCEL,
            }:
                from orchestrator.graph_runtime import GraphLifecycleSignalAcceptor

                await GraphLifecycleSignalAcceptor().accept(
                    session,
                    run_id=run_id,
                    signal_type=signal_type.value,
                    enqueued_position=enqueued_position,
                    payload=payload,
                )
                await commit_with_event_outbox(session)
                return await self._apply_graph_obligation(run_id, f"signal:{enqueued_position}")
            try:
                await self._handle_signal(
                    run_id,
                    signal_type,
                    payload,
                    session,
                    service,
                    signal_position=enqueued_position,
                )
                store = create_wired_event_store_v2(session)
                processed_event = SignalProcessed(
                    run_id=run_id,
                    event_type="signal_processed",
                    enqueued_position=enqueued_position,
                )
                await store.append([processed_event])
            except (InvalidTransitionError, RetiredAgentRunnerError, RunNotFoundError):
                # Signal is stale — run already moved past this state.
                # Rollback the failed attempt then mark processed so the
                # signal is not retried indefinitely.
                await rollback_with_event_outbox(session)
                logger.warning(
                    "SignalConsumer: rejecting %s for run %s — discarding",
                    signal_type.value,
                    run_id,
                )
                async with self._session_factory() as fresh_session:
                    fresh_store = create_wired_event_store_v2(fresh_session)
                    stale_processed = SignalProcessed(
                        run_id=run_id,
                        event_type="signal_processed",
                        enqueued_position=enqueued_position,
                    )
                    await fresh_store.append([stale_processed])
                    await commit_with_event_outbox(fresh_session)
                return True
            except GraphLifecycleQuiescenceError as exc:
                await rollback_with_event_outbox(session)
                logger.exception(
                    "SignalConsumer: lifecycle quiescence incomplete for run %s; "
                    "signal remains pending",
                    run_id,
                )
                del exc
                return False
            except Exception:
                await rollback_with_event_outbox(session)
                logger.exception(
                    "SignalConsumer: error handling %s for run %s — rolled back",
                    signal_type.value,
                    run_id,
                )
                return False
            await commit_with_event_outbox(session)
        return True

    async def _handle_signal(
        self,
        run_id: str,
        signal_type: WorkflowSignal,
        payload: dict[str, Any] | None,
        session: AsyncSession,
        service: WorkflowService,
        signal_position: int | None = None,
    ) -> None:
        """Dispatch to the appropriate typed handler."""
        if signal_type == WorkflowSignal.RUN_START:
            await self._handle_run_start(run_id, payload, session, service)
        elif signal_type == WorkflowSignal.RESUME:
            await self._handle_resume(
                run_id, payload, session, service, signal_position=signal_position
            )
        elif signal_type == WorkflowSignal.PAUSE:
            await self._handle_pause(
                run_id, payload, session, service, signal_position=signal_position
            )
        elif signal_type == WorkflowSignal.CANCEL:
            await self._handle_cancel(run_id, payload, session, service)
        elif signal_type == WorkflowSignal.ACTIVITY_COMPLETED:
            await self._handle_activity_completed(run_id, payload, session, service)
        elif signal_type == WorkflowSignal.ACTIVITY_VERIFIED:
            await self._handle_activity_verified(run_id, payload, session, service)
        else:
            logger.warning(
                "SignalConsumer: unhandled signal type %s for run %s",
                signal_type.value,
                run_id,
            )

    # ------------------------------------------------------------------
    # Typed handlers
    # ------------------------------------------------------------------

    async def _handle_run_start(
        self,
        run_id: str,
        payload: dict[str, Any] | None,
        session: AsyncSession,
        service: WorkflowService,
    ) -> None:
        """RUN_START: DRAFT → ACTIVE, create the selected run driver, register."""
        from orchestrator.workflow.service import ensure_executable_agent_runner

        current_run = await service.get_run(run_id)
        ensure_executable_agent_runner(current_run.agent_runner_type)
        if self._workflow_preparer is not None:
            prepared = await self._workflow_preparer(run_id, payload)
            if not prepared:
                if getattr(current_run, "execution_mode", "legacy") == "graph":
                    raise GraphLifecycleQuiescenceError("graph start preparation did not complete")
                logger.info(
                    "SignalConsumer: RUN_START for %s did not activate; preparation failed",
                    run_id,
                )
                return

        if getattr(current_run, "execution_mode", "legacy") == "graph":
            self._graph_admission_blocked.discard(run_id)
            if await self.arm_graph_run(run_id, allow_unseeded=True):
                logger.info("SignalConsumer: RUN_START for %s — graph driver registered", run_id)
            elif not self.graph_driver_ownership(run_id).owned:
                raise GraphLifecycleQuiescenceError(
                    "graph start accepted but no graph driver could be armed"
                )
            return

        run = await service.apply_start_run(run_id)

        workflow = RunWorkflow(
            run_id=run_id,
            agent_runner_type=run.agent_runner_type,
            agent_runner_config=run.agent_runner_config,
        )
        self._active_workflows[run_id] = workflow
        logger.info("SignalConsumer: RUN_START for %s — workflow registered", run_id)

        if self._workflow_runner is not None:
            asyncio.create_task(self._safe_run_workflow(run_id, workflow))

    async def _handle_resume(
        self,
        run_id: str,
        payload: dict[str, Any] | None,
        session: AsyncSession,
        service: WorkflowService,
        signal_position: int | None = None,
    ) -> None:
        """RESUME: PAUSED → ACTIVE, create RunWorkflow, register."""
        from orchestrator.config.enums import AgentRunnerType as _AT

        agent_runner_type: _AT | None = None
        agent_runner_config: dict[str, Any] | None = None
        resume_strategy: str | None = None
        if payload:
            if "agent_runner_type" in payload:
                agent_runner_type = _AT(payload["agent_runner_type"])
            agent_runner_config = payload.get("agent_runner_config")
            resume_strategy = payload.get("resume_strategy")

        current_run = await service.get_run(run_id)
        from orchestrator.workflow.service import ensure_executable_agent_runner

        ensure_executable_agent_runner(current_run.agent_runner_type, agent_runner_type)
        if getattr(current_run, "execution_mode", "legacy") == "graph":
            if resume_strategy not in {None, "continue"}:
                raise GraphLifecycleQuiescenceError("graph resume supports only continue strategy")
            from orchestrator.graph_runtime import GraphConflictResolutionJobs

            if await GraphConflictResolutionJobs(self._session_factory).has_active(run_id):
                raise GraphLifecycleQuiescenceError(
                    "conflict-resolution job owns the paused graph worktree"
                )
            clarification_continuation = (payload or {}).get("source") == "clarification_response"
            requested_continuation = None
            if clarification_continuation:
                from orchestrator.graph import (
                    GraphContinuationDecision,
                    GraphContinuationIdentity,
                    decide_graph_continuation_delivery,
                )
                from orchestrator.graph_runtime import read_graph_continuation_facts

                request_id = (payload or {}).get("clarification_request_id")
                pause_position = (payload or {}).get("clarification_pause_position")
                pause_obligation_id = (payload or {}).get("clarification_pause_obligation_id")
                if not isinstance(request_id, str) or not request_id:
                    raise GraphLifecycleQuiescenceError(
                        "graph clarification resume lacks stable request identity"
                    )
                requested_continuation = GraphContinuationDecision(
                    disposition="apply_resume",
                    identity=GraphContinuationIdentity(
                        source="clarification_response",
                        request_id=request_id,
                        pause_position=pause_position if isinstance(pause_position, int) else None,
                        pause_obligation_id=(
                            pause_obligation_id if isinstance(pause_obligation_id, str) else None
                        ),
                    ),
                    expected_pause_reason=(payload or {}).get("expected_pause_reason"),
                    expected_pause_position=(
                        pause_position if isinstance(pause_position, int) else None
                    ),
                )
                facts = await read_graph_continuation_facts(
                    session,
                    run_id,
                    clarification_request_id=request_id,
                    physical_owner=self.graph_driver_ownership(run_id).owned,
                )
                before = decide_graph_continuation_delivery(facts, requested_continuation)
                if before.disposition == "reject":
                    logger.info(
                        "SignalConsumer: graph clarification continuation for %s rejected "
                        "before preparation: %s",
                        run_id,
                        before.reason,
                    )
                    return
            if self._workflow_preparer is not None:
                prepared = await self._workflow_preparer(run_id, payload)
                if not prepared:
                    raise GraphLifecycleQuiescenceError("graph resume preparation did not complete")
            if requested_continuation is not None:
                from orchestrator.graph import decide_graph_continuation_delivery
                from orchestrator.graph_runtime import read_graph_continuation_facts

                facts = await read_graph_continuation_facts(
                    session,
                    run_id,
                    clarification_request_id=requested_continuation.identity.request_id,
                    physical_owner=self.graph_driver_ownership(run_id).owned,
                )
                after = decide_graph_continuation_delivery(facts, requested_continuation)
                if after.disposition == "reject":
                    logger.info(
                        "SignalConsumer: graph clarification continuation for %s rejected "
                        "after preparation: %s",
                        run_id,
                        after.reason,
                    )
                    return
            if agent_runner_type is not None or agent_runner_config is not None:
                await service.apply_graph_runner_selection(
                    run_id,
                    agent_runner_type=agent_runner_type,
                    agent_runner_config=agent_runner_config,
                )
            accepted = await self._accept_graph_resume(
                run_id,
                payload,
                signal_position=signal_position,
                continuation=requested_continuation,
            )
            if accepted == "reject":
                if clarification_continuation:
                    logger.info(
                        "SignalConsumer: stale graph clarification continuation for %s no-oped",
                        run_id,
                    )
                    return
                raise GraphLifecycleQuiescenceError(
                    "graph resume was not accepted by graph lifecycle policy"
                )
            if accepted == "retry_finalization":
                return
            self._graph_admission_blocked.discard(run_id)
            if (
                not await self.arm_graph_run(run_id)
                and not self.graph_driver_ownership(run_id).owned
            ):
                from orchestrator.graph_runtime import read_graph_lifecycle_view

                async with self._session_factory() as view_session:
                    view = await read_graph_lifecycle_view(view_session, run_id)
                if view.status != "completed":
                    raise GraphLifecycleQuiescenceError(
                        "graph resume accepted but no graph driver could be armed"
                    )
            return
        from orchestrator.workflow.legacy_policy import (
            LegacyRunFacts,
            ManualSkipContinuationFacts,
            ManualSkipContinuationIdentity,
            decide_manual_skip_continuation_delivery,
            decide_legacy_resume_delivery,
        )

        manual_skip_continuation = (payload or {}).get("source") == "manual_skip"
        if manual_skip_continuation:
            try:
                identity = ManualSkipContinuationIdentity(
                    run_id=run_id,
                    skipped_step_id=(payload or {})["skipped_step_id"],
                    skipped_step_index=(payload or {})["skipped_step_index"],
                    accepted_progression_id=(payload or {})["accepted_progression_id"],
                    expected_current_step_index=(payload or {})["expected_current_step_index"],
                )
            except (KeyError, TypeError, ValueError):
                logger.info("SignalConsumer: invalid manual-skip continuation for %s", run_id)
                return

            async def delivery_facts(
                run: Any, session: AsyncSession
            ) -> ManualSkipContinuationFacts:
                from orchestrator.db import SqliteEventStore
                from orchestrator.workflow import StepSkipped, deserialize_event

                accepted_progression_id: str | None = None
                for stored in await SqliteEventStore(session).get_stream(run_id):
                    if stored.event_type != "step_skipped":
                        continue
                    event = deserialize_event(stored.event_type, stored.payload)
                    if (
                        isinstance(event, StepSkipped)
                        and event.step_id == identity.skipped_step_id
                        and event.step_index == identity.skipped_step_index
                        and event.skip_reason == "manual_skip"
                    ):
                        accepted_progression_id = (
                            event.accepted_progression_id or f"event-position:{stored.position}"
                        )
                indexed_step = (
                    run.steps[identity.skipped_step_index]
                    if 0 <= identity.skipped_step_index < len(run.steps)
                    else None
                )
                return ManualSkipContinuationFacts(
                    status=RunStatus(self._status_value(run.status)),
                    pause_reason=run.pause_reason,
                    current_step_index=run.current_step_index,
                    skipped_step_id=indexed_step.id if indexed_step is not None else None,
                    skipped_step_index=(
                        identity.skipped_step_index if indexed_step is not None else None
                    ),
                    skipped_step_accepted=(
                        indexed_step is not None
                        and indexed_step.skipped
                        and indexed_step.skip_reason == "manual_skip"
                        and indexed_step.completed
                    ),
                    accepted_progression_id=accepted_progression_id,
                    executable_runner=(
                        run.agent_runner_type is not None and run.agent_runner_type != _AT.RETIRED
                    ),
                )

            async with self._session_factory() as before_session:
                before = decide_manual_skip_continuation_delivery(
                    await delivery_facts(current_run, before_session), identity
                )
            if not before.rearm:
                logger.info(
                    "SignalConsumer: manual-skip continuation for %s is stale: %s",
                    run_id,
                    before.reason,
                )
                return
            if self._workflow_preparer is not None:
                prepared = await self._workflow_preparer(run_id, payload)
                if not prepared:
                    logger.info(
                        "SignalConsumer: manual-skip preparation for %s did not complete", run_id
                    )
                    return
            # Preparation may yield while another session accepts an operator
            # pause. Reserve the writer, then reload and recheck the exact
            # accepted progression under that reservation. Keep it through
            # registration and SignalProcessed so a later pause cannot slip
            # between the read and physical rearm.
            current_run = await service.reserve_legacy_manual_skip_rearm(run_id)
            after = decide_manual_skip_continuation_delivery(
                await delivery_facts(current_run, session), identity
            )
            if not after.rearm:
                logger.info(
                    "SignalConsumer: manual-skip continuation for %s lost ownership: %s",
                    run_id,
                    after.reason,
                )
                return
            if run_id in self._active_workflows:
                return
            workflow = RunWorkflow(
                run_id=run_id,
                agent_runner_type=current_run.agent_runner_type,
                agent_runner_config=current_run.agent_runner_config,
            )
            self._active_workflows[run_id] = workflow
            if self._workflow_runner is not None:
                asyncio.create_task(self._safe_run_workflow(run_id, workflow))
            logger.info("SignalConsumer: manual-skip rearmed workflow for %s", run_id)
            return

        clarification_continuation = (payload or {}).get("source") == "clarification_response"
        delivery = decide_legacy_resume_delivery(
            LegacyRunFacts(
                status=RunStatus(self._status_value(current_run.status)),
                pause_reason=current_run.pause_reason,
                last_error=current_run.last_error,
                executable_runner=(
                    current_run.agent_runner_type is not None
                    and current_run.agent_runner_type != _AT.RETIRED
                ),
            ),
            clarification_continuation=clarification_continuation,
        )
        if not delivery.apply_transition:
            logger.info(
                "SignalConsumer: RESUME transition not reapplied for %s: %s",
                run_id,
                delivery.reason,
            )
            if delivery.rearm_workflow and run_id not in self._active_workflows:
                current_run = await service.reserve_legacy_resume_rearm(run_id)
                fresh_delivery = decide_legacy_resume_delivery(
                    LegacyRunFacts(
                        status=RunStatus(self._status_value(current_run.status)),
                        pause_reason=current_run.pause_reason,
                        last_error=current_run.last_error,
                        executable_runner=(
                            current_run.agent_runner_type is not None
                            and current_run.agent_runner_type != _AT.RETIRED
                        ),
                    ),
                    clarification_continuation=clarification_continuation,
                )
                if fresh_delivery.apply_transition or not fresh_delivery.rearm_workflow:
                    return
                workflow = RunWorkflow(
                    run_id=run_id,
                    agent_runner_type=current_run.agent_runner_type,
                    agent_runner_config=current_run.agent_runner_config,
                )
                self._active_workflows[run_id] = workflow
                if self._workflow_runner is not None:
                    asyncio.create_task(self._safe_run_workflow(run_id, workflow))
            return

        if self._workflow_preparer is not None:
            prepared = await self._workflow_preparer(run_id, payload)
            if not prepared:
                if getattr(current_run, "execution_mode", "legacy") == "graph":
                    raise GraphLifecycleQuiescenceError("graph resume preparation did not complete")
                logger.info(
                    "SignalConsumer: RESUME for %s did not activate; preparation failed",
                    run_id,
                )
                return

        conditional_resume: dict[str, Any] = {}
        if clarification_continuation:
            conditional_resume["clarification_continuation"] = True
        if payload is not None and "expected_pause_reason" in payload:
            conditional_resume.update(
                expected_pause_reason=payload["expected_pause_reason"],
                expected_last_error=payload.get("expected_last_error"),
            )
        if payload is not None and isinstance(payload.get("expected_pause_position"), int):
            conditional_resume["expected_pause_position"] = payload["expected_pause_position"]
        conditional_resume["resume_signal_position"] = signal_position
        run = await service.apply_resume_run(
            run_id,
            agent_runner_type=agent_runner_type,
            agent_runner_config=agent_runner_config,
            resume_strategy=resume_strategy,
            **conditional_resume,
        )

        if run.status != RunStatus.ACTIVE:
            logger.info(
                "SignalConsumer: conditional RESUME for %s was not applied",
                run_id,
            )
            return

        run = await service.reserve_legacy_resume_rearm(run_id)
        fresh_delivery = decide_legacy_resume_delivery(
            LegacyRunFacts(
                status=RunStatus(self._status_value(run.status)),
                pause_reason=run.pause_reason,
                last_error=run.last_error,
                executable_runner=(
                    run.agent_runner_type is not None and run.agent_runner_type != _AT.RETIRED
                ),
            ),
            clarification_continuation=clarification_continuation,
        )
        if fresh_delivery.apply_transition or not fresh_delivery.rearm_workflow:
            return

        workflow = RunWorkflow(
            run_id=run_id,
            agent_runner_type=run.agent_runner_type,
            agent_runner_config=run.agent_runner_config,
        )
        self._active_workflows[run_id] = workflow
        logger.info("SignalConsumer: RESUME for %s — workflow registered", run_id)

        if self._workflow_runner is not None:
            asyncio.create_task(self._safe_run_workflow(run_id, workflow))

    async def _accept_graph_resume(
        self,
        run_id: str,
        payload: dict[str, Any] | None,
        *,
        signal_position: int | None,
        continuation: Any | None = None,
    ) -> Literal["apply_resume", "rearm_physical", "retry_finalization", "noop", "reject"]:
        """Apply an identified graph resume; only an operator request reopens failure."""
        from orchestrator.graph import (
            Actor,
            ActorKind,
            GraphCommandContext,
            decide_graph_continuation_delivery,
            run_state,
        )
        from orchestrator.graph_runtime import (
            GraphController,
            GraphEventStore,
            StaleProjectionError,
        )
        from orchestrator.workflow.graph_driver import SystemClock, UuidIdGenerator

        async with self._session_factory() as session:
            store = GraphEventStore(session)
            await store.ensure_runtime_projection_checkpoint(run_id)
            projection, _, _ = await store.load_projection_with_tail(run_id)
            # Rebuilds are disposable read-model maintenance, but they must
            # survive this session so the newly armed driver can read them.
            await session.commit()
        state = run_state(projection)
        if continuation is None and isinstance((payload or {}).get("operator_request_id"), str):
            from orchestrator.graph import (
                GraphContinuationDecision,
                GraphContinuationIdentity,
            )

            continuation = GraphContinuationDecision(
                disposition="apply_resume",
                identity=GraphContinuationIdentity(
                    source="operator",
                    request_id=(payload or {})["operator_request_id"],
                ),
            )
        if continuation is not None:
            from orchestrator.graph_runtime import read_graph_continuation_facts

            async with self._session_factory() as evidence_session:
                facts = await read_graph_continuation_facts(
                    evidence_session,
                    run_id,
                    clarification_request_id=continuation.identity.request_id,
                    physical_owner=self.graph_driver_ownership(run_id).owned,
                )
            disposition = decide_graph_continuation_delivery(
                facts,
                continuation,
                operator_authorized=continuation.identity.source == "operator",
            )
            if disposition.disposition == "reject":
                return "reject"
            if disposition.disposition == "rearm_physical":
                return "rearm_physical"
            if disposition.disposition == "noop":
                return "noop"
            if disposition.disposition == "retry_finalization":
                from orchestrator.workflow.graph_finalization import GraphRunFinalizer

                await GraphRunFinalizer(self._session_factory).ensure_receipt(run_id)
                return "retry_finalization"
        if state == "failed" and not (payload or {}).get("operator_request_id"):
            logger.warning(
                "SignalConsumer: RESUME for failed graph %s lacks operator request",
                run_id,
            )
            return "reject"
        if state not in {"failed", "paused", "resuming", "active", "completed"}:
            return "reject"
        if state in {"resuming", "active", "completed"}:
            return "noop"
        request_id = (payload or {}).get("operator_request_id")
        actor = (
            Actor(kind=ActorKind.HUMAN, id=request_id, role="operator")
            if isinstance(request_id, str) and request_id
            else Actor(kind=ActorKind.SYSTEM)
        )
        controller = GraphController(
            self._session_factory,
            SystemClock(),
            UuidIdGenerator(),
            auto_dispatch=False,
            journal_max_bytes=self._journal_max_bytes,
        )
        for _ in range(4):
            if continuation is not None:
                from orchestrator.graph_runtime import read_graph_continuation_facts

                async with self._session_factory() as evidence_session:
                    retry_facts = await read_graph_continuation_facts(
                        evidence_session,
                        run_id,
                        clarification_request_id=continuation.identity.request_id,
                        physical_owner=self.graph_driver_ownership(run_id).owned,
                    )
                retry_disposition = decide_graph_continuation_delivery(
                    retry_facts,
                    continuation,
                    operator_authorized=continuation.identity.source == "operator",
                )
                if retry_disposition.disposition != "apply_resume":
                    return retry_disposition.disposition
                position = retry_facts.observed_graph_position
                if position is None:
                    return "reject"
            else:
                position = await controller.current_position(run_id)
            if self._graph_resume_preposition_barrier is not None:
                await self._graph_resume_preposition_barrier(run_id, position)
            if self._graph_resume_acceptance_barrier is not None:
                await self._graph_resume_acceptance_barrier(run_id, position)
            try:
                result = await controller.handle_command(
                    run_id,
                    position,
                    "resume",
                    {
                        "trigger": f"signal:{signal_position or request_id or 'resume'}",
                        "continuation_request_id": (
                            continuation.identity.request_id if continuation is not None else None
                        ),
                        "continuation_pause_obligation_id": (
                            continuation.identity.pause_obligation_id
                            if continuation is not None
                            else None
                        ),
                    },
                    context=GraphCommandContext(
                        run_id=run_id,
                        current_graph_position=position,
                        actor=actor,
                    ),
                )
            except StaleProjectionError:
                continue
            if any(event.event_type == "run_lifecycle_changed" for event in result.events):
                return "apply_resume"
            state = run_state(await controller.read_projection(run_id))
            if state in {"resuming", "active"}:
                return "noop"
        return "reject"

    async def _handle_pause(
        self,
        run_id: str,
        payload: dict[str, Any] | None,
        session: AsyncSession,
        service: WorkflowService,
        signal_position: int | None = None,
    ) -> None:
        """PAUSE: with active workflow → remove; then apply PAUSED directly."""
        reason: str = (payload.get("reason") if payload else None) or "signal_pause"
        error_detail: str | None = payload.get("error_detail") if payload else None

        if run_id in self._active_workflows:
            del self._active_workflows[run_id]
            logger.info("SignalConsumer: PAUSE for %s with active workflow — removed", run_id)

        await self._quiesce_graph_lifecycle(
            run_id,
            reason=reason,
            retry_after_recovery=True,
        )

        current_run = await service.get_run(run_id)
        if getattr(current_run, "execution_mode", "legacy") == "graph":
            from orchestrator.workflow.graph_driver import apply_graph_pause_after_quiescence

            try:
                await apply_graph_pause_after_quiescence(
                    self._session_factory,
                    run_id,
                    reason=reason,
                    error_detail=error_detail,
                    lifecycle_obligation_id=(
                        f"signal:{signal_position}" if signal_position is not None else None
                    ),
                    journal_max_bytes=self._journal_max_bytes,
                )
            except Exception as exc:
                raise GraphLifecycleQuiescenceError(
                    f"graph lifecycle pause did not apply after quiescence: {exc}"
                ) from exc

        if getattr(current_run, "execution_mode", "legacy") != "graph":
            await service.apply_pause_run(
                run_id,
                reason=reason,
                error_detail=error_detail,
                refresh_existing=False,
            )
        logger.info("SignalConsumer: PAUSE applied for %s (reason=%s)", run_id, reason)

    async def _handle_cancel(
        self,
        run_id: str,
        payload: dict[str, Any] | None,
        session: AsyncSession,
        service: WorkflowService,
    ) -> None:
        """CANCEL: with active workflow → remove; then apply CANCELLED."""
        reason: str | None = payload.get("reason") if payload else None

        if run_id in self._active_workflows:
            del self._active_workflows[run_id]
            logger.info("SignalConsumer: CANCEL for %s with active workflow — removed", run_id)

        current_run = await service.get_run(run_id)
        if getattr(current_run, "execution_mode", "legacy") == "graph":
            from orchestrator.workflow.graph_driver import apply_graph_cancel_until_terminal

            await self._quiesce_graph_lifecycle(
                run_id,
                reason=reason or "manual_cancel",
                retry_after_recovery=False,
            )
            await apply_graph_cancel_until_terminal(
                self._session_factory,
                run_id,
                reason=reason,
                journal_max_bytes=self._journal_max_bytes,
            )

        if getattr(current_run, "execution_mode", "legacy") != "graph":
            await service.apply_cancel_run(run_id, reason=reason)
        logger.info("SignalConsumer: CANCEL applied for %s", run_id)

    async def _handle_activity_completed(
        self,
        run_id: str,
        payload: dict[str, Any] | None,
        session: AsyncSession,
        service: WorkflowService,
    ) -> None:
        """ACTIVITY_COMPLETED: deliver to RunWorkflow if active, else direct service call."""
        workflow = self._active_workflows.get(run_id)
        if workflow is not None:
            await workflow.handle_activity_completed(session, service, payload)
        else:
            task_id: str | None = (payload or {}).get("task_id")
            if task_id:
                from orchestrator.workflow.legacy_policy import (
                    LegacyActivityDeliveryAction,
                    decide_legacy_activity_delivery,
                )

                run = await service.get_run(run_id)
                delivery = decide_legacy_activity_delivery(
                    RunStatus(self._status_value(run.status)),
                    LegacyActivityDeliveryAction.COMPLETED,
                )
                if not delivery.deliver:
                    logger.info(
                        "SignalConsumer: not delivering ACTIVITY_COMPLETED for %s: %s",
                        run_id,
                        delivery.reason,
                    )
                    return
                await service.apply_submission(run_id, task_id)
            else:
                logger.warning("SignalConsumer: ACTIVITY_COMPLETED for %s missing task_id", run_id)

    async def _handle_activity_verified(
        self,
        run_id: str,
        payload: dict[str, Any] | None,
        session: AsyncSession,
        service: WorkflowService,
    ) -> None:
        """ACTIVITY_VERIFIED: deliver to RunWorkflow if active, else direct service call."""
        workflow = self._active_workflows.get(run_id)
        if workflow is not None:
            await workflow.handle_activity_verified(session, service, payload)
        else:
            task_id: str | None = (payload or {}).get("task_id")
            if task_id:
                from orchestrator.workflow.legacy_policy import (
                    LegacyActivityDeliveryAction,
                    decide_legacy_activity_delivery,
                )

                run = await service.get_run(run_id)
                delivery = decide_legacy_activity_delivery(
                    RunStatus(self._status_value(run.status)),
                    LegacyActivityDeliveryAction.VERIFIED,
                )
                if not delivery.deliver:
                    logger.info(
                        "SignalConsumer: not delivering ACTIVITY_VERIFIED for %s: %s",
                        run_id,
                        delivery.reason,
                    )
                    return
                await service.apply_verification(run_id, task_id)
            else:
                logger.warning("SignalConsumer: ACTIVITY_VERIFIED for %s missing task_id", run_id)

    @staticmethod
    def _status_value(status: Any) -> Any:
        return getattr(status, "value", status)

    # ------------------------------------------------------------------
    # Workflow task wrapper
    # ------------------------------------------------------------------

    async def _safe_run_workflow(self, run_id: str, workflow: RunWorkflow) -> None:
        """Run *workflow* via the injected runner, cleaning up on completion."""
        try:
            if self._workflow_runner is not None:
                await self._workflow_runner(workflow)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("SignalConsumer: workflow for %s failed", run_id)
        finally:
            self._active_workflows.pop(run_id, None)

    async def arm_graph_run(self, run_id: str, *, allow_unseeded: bool = False) -> bool:
        """Start (or re-arm) the graph driver for a run, guarding double-arm.

        Used by RUN_START, RESUME, and startup recovery. Returns True if a
        driver task was started, False if no graph runner is configured or the
        run is already being driven. The GraphRunDriver is re-enterable, so a
        re-arm after a restart resumes the run from its durable graph position
        without re-seeding.
        """
        if self._graph_runner is None:
            return False
        if run_id in self._graph_admission_blocked:
            return False
        if self._graph_lifecycle_view_reader is not None:
            view = await self._graph_lifecycle_view_reader(run_id)
        else:
            from orchestrator.graph_runtime import read_graph_lifecycle_view

            async with self._session_factory() as session:
                view = await read_graph_lifecycle_view(session, run_id)
        active = (
            view.run_state in {"active", "resuming"}
            or (view.run_state in {None, "draft", "queued"} and allow_unseeded)
            or view.status in {"finalizing", "finalization_failed"}
        )
        if not active or view.pending_stop or run_id in self._graph_admission_blocked:
            return False
        if run_id in self._active_graph_runs:
            return False
        logger.info("SignalConsumer: arming graph driver for %s", run_id)
        self._active_graph_runs.add(run_id)
        generation = self._graph_driver_generations.get(run_id, 0) + 1
        self._graph_driver_generations[run_id] = generation
        self._graph_driver_tasks[run_id] = asyncio.create_task(
            self._safe_run_graph_driver(run_id, generation)
        )
        return True

    async def _quiesce_graph_lifecycle(
        self,
        run_id: str,
        *,
        reason: str,
        runner_loss: bool = False,
        retry_after_recovery: bool = False,
    ) -> None:
        """Fence admission, remove every owner, and prove graph leases are inactive."""
        self._graph_admission_blocked.add(run_id)
        lock = self._graph_quiescence_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            try:
                if self._graph_execution_quiescence_preparer is not None:
                    self._graph_execution_quiescence_preparer(
                        run_id,
                        runner_loss,
                        retry_after_recovery,
                    )
                await self._quiesce_graph_run(run_id)
                if self._graph_execution_quiescer is not None:
                    await self._graph_execution_quiescer(
                        run_id,
                        runner_loss,
                        retry_after_recovery,
                    )
                if self._graph_safe_effect_drainer is not None:
                    await self._graph_safe_effect_drainer(
                        run_id,
                        reason,
                        retry_after_recovery,
                    )
                if self.graph_driver_ownership(run_id).owned:
                    raise GraphLifecycleQuiescenceError(
                        f"graph driver ownership remains for run {run_id}"
                    )
                if self._graph_owner_checker is not None and self._graph_owner_checker(run_id):
                    raise GraphLifecycleQuiescenceError(
                        f"runner process ownership remains for run {run_id}"
                    )
                if (
                    self._graph_safe_effect_drainer is not None
                    and await self._active_graph_lease_count(run_id)
                ):
                    raise GraphLifecycleQuiescenceError(
                        f"active graph leases remain for run {run_id}"
                    )
            except asyncio.CancelledError:
                raise
            except GraphLifecycleQuiescenceError:
                raise
            except Exception as exc:
                raise GraphLifecycleQuiescenceError(
                    f"graph lifecycle quiescence failed for run {run_id}: {exc}"
                ) from exc

    async def _active_graph_lease_count(self, run_id: str) -> int:
        from orchestrator.graph import leases_view
        from orchestrator.graph_runtime import GraphEventStore

        async with self._session_factory() as session:
            checkpoint = await GraphEventStore(session).read_current_projection_view(run_id)
        if checkpoint is None:
            return 0
        return sum(lease.state == "active" for lease in leases_view(checkpoint.projection).values())

    def graph_driver_ownership(self, run_id: str) -> GraphDriverOwnership:
        """Return bounded public ownership facts without exposing task containers."""
        task = self._graph_driver_tasks.get(run_id)
        if task is None:
            task_state: Literal["absent", "running", "finished", "cancelled"] = "absent"
        elif task.cancelled():
            task_state = "cancelled"
        elif task.done():
            task_state = "finished"
        else:
            task_state = "running"
        return GraphDriverOwnership(
            run_id=run_id,
            owned=(run_id in self._active_graph_runs and task is not None and not task.done()),
            generation=self._graph_driver_generations.get(run_id, 0),
            task_state=task_state,
            reconciliation_attempts=0,
        )

    async def _quiesce_graph_run(self, run_id: str, *, server_shutdown: bool = False) -> None:
        """Cancel and await this consumer's graph driver before ownership moves."""
        task = self._graph_driver_tasks.get(run_id)
        if task is not None and not task.done():
            if server_shutdown:
                self._server_shutdown_graph_runs.add(run_id)
            logger.info(
                "SignalConsumer: cancelling graph driver for %s (server_shutdown=%s)",
                run_id,
                server_shutdown,
            )
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._graph_driver_tasks.pop(run_id, None)
        self._active_graph_runs.discard(run_id)

    async def _safe_run_graph_driver(self, run_id: str, generation: int) -> None:
        """Run a graph driver via the injected callback, cleaning up on completion."""
        try:
            if self._graph_runner is not None:
                await self._graph_runner(run_id)
        except asyncio.CancelledError:
            if run_id in self._server_shutdown_graph_runs:
                # Do this while the application still owns a live database
                # engine.  Cancellation is deliberately re-raised below so
                # shutdown semantics remain intact.
                from orchestrator.workflow.graph_driver import apply_graph_server_shutdown_pause

                try:
                    await apply_graph_server_shutdown_pause(
                        self._session_factory,
                        self._create_service,
                        run_id,
                        journal_max_bytes=self._journal_max_bytes,
                    )
                except Exception:
                    logger.exception(
                        "SignalConsumer: failed to persist graph shutdown pause for %s", run_id
                    )
                finally:
                    self._server_shutdown_graph_runs.discard(run_id)
            logger.info("SignalConsumer: graph driver for %s cancelled", run_id)
            raise
        except Exception as exc:
            logger.exception("SignalConsumer: graph driver for %s failed", run_id)
            # ``GraphRunDriver`` owns its ordinary drive-loop pause bridge, but
            # construction, seed, and other setup failures can escape before
            # that bridge is entered.  The consumer is the last lifecycle
            # owner still guaranteed to be present.  Persist the exact failure
            # rather than silently discarding the task and stranding ACTIVE.
            # A driver that already paused itself is observed as PAUSED and is
            # left untouched, so this does not duplicate its transition.
            await self._pause_crashed_graph_run(run_id, error_detail=str(exc))
        finally:
            try:
                await self._settle_graph_activation_after_driver_exit(run_id)
            except Exception:
                logger.exception(
                    "SignalConsumer: failed to settle unstarted graph activation for %s",
                    run_id,
                )
            # A stale task must never clear a newer driver's ownership marker.
            if self._graph_driver_generations.get(run_id) == generation:
                self._graph_driver_tasks.pop(run_id, None)
                self._active_graph_runs.discard(run_id)

    async def _settle_graph_activation_after_driver_exit(self, run_id: str) -> None:
        """Receipt graph start only after canonical activation; block an empty exit."""
        from orchestrator.db import commit_with_event_outbox
        from orchestrator.graph_runtime import (
            GraphLifecycleSignalAcceptor,
            read_graph_lifecycle_view,
        )

        async with self._session_factory() as session:
            view = await read_graph_lifecycle_view(session, run_id)
            acceptor = GraphLifecycleSignalAcceptor()
            obligations = await acceptor.pending(session, run_id)
            changed = False
            for obligation in obligations:
                if obligation.signal_type != "run_start":
                    continue
                if view.run_state in {None, "draft", "queued"}:
                    if obligation.status != "pending":
                        continue
                    await acceptor.mark_blocked(
                        session,
                        obligation.obligation_id,
                        "graph driver exited before canonical activation",
                    )
                else:
                    await acceptor.mark_applied(session, obligation.obligation_id)
                changed = True
            if changed:
                await commit_with_event_outbox(session)

    async def _pause_crashed_graph_run(self, run_id: str, *, error_detail: str) -> None:
        """Best-effort durable pause of an ACTIVE/STOPPING escaped graph run.

        Each retry constructs both a fresh session and a fresh service.  That
        matters for setup failures caused by a poisoned transaction or stale
        connection: reusing either object would make a bounded retry illusory.
        A concurrent terminal transition wins because every attempt rereads
        the run before applying the pause.
        """
        for attempt in range(1, _GRAPH_CRASH_PAUSE_ATTEMPTS + 1):
            try:
                async with self._session_factory() as session:
                    service = await self._create_service(session)
                    from orchestrator.graph_runtime import read_graph_lifecycle_view

                    view = await read_graph_lifecycle_view(session, run_id)
                    if "pause" not in view.available_actions:
                        return
                    await service.pause_run(
                        run_id,
                        reason="graph_driver_crashed",
                        error_detail=error_detail,
                    )
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                if attempt == _GRAPH_CRASH_PAUSE_ATTEMPTS:
                    # This is the last-resort lifecycle bridge.  Preserve the
                    # original runner error on every attempted transition and
                    # absorb persistence exhaustion so the graph task cannot
                    # produce a second, unobserved exception.
                    logger.exception(
                        "SignalConsumer: failed to persist graph crash pause for %s "
                        "after %d attempts",
                        run_id,
                        _GRAPH_CRASH_PAUSE_ATTEMPTS,
                    )
                    return
                logger.warning(
                    "SignalConsumer: graph crash pause attempt %d/%d failed for %s; "
                    "retrying with a fresh session",
                    attempt,
                    _GRAPH_CRASH_PAUSE_ATTEMPTS,
                    run_id,
                    exc_info=True,
                )

    # ------------------------------------------------------------------
    # Startup redelivery
    # ------------------------------------------------------------------

    async def _redeliver_on_startup(self) -> None:
        """Re-dispatch signals for runs with no active workflow (crash recovery).

        Queries events_v2 for run_ids with unprocessed SignalEnqueued events.
        Filters to runs where is_active() is False (no active RunWorkflow).
        Re-dispatched through the normal _process_run path.
        """
        run_ids = await self._find_pending_run_ids()

        from orchestrator.db import RunRepository

        redelivery_ids: list[str] = []
        async with self._session_factory() as session:
            repo = RunRepository(session)
            for run_id in run_ids:
                run = await repo.get(run_id)
                if run.execution_mode == "graph" or not self._projector.is_active(run_id):
                    redelivery_ids.append(run_id)

        if redelivery_ids:
            logger.info(
                "SignalConsumer: startup redelivery — %d run(s) with pending signals",
                len(redelivery_ids),
            )

        for run_id in redelivery_ids:
            await self._process_run(run_id)
