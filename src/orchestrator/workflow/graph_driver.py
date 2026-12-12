"""Production driver for graph-backed runs."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.artifacts import (
    ArtifactRootResolutionError,
    ArtifactRootResolver,
    ArtifactStoreResolver,
)

from orchestrator.config.enums import AgentRunnerType
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from orchestrator.config.models import RoutineConfig
from orchestrator.db import GraphOutboxModel, is_retriable_sqlite_write_conflict
from orchestrator.git import dirty_paths, find_leaked_paths, resolve_main_worktree
from orchestrator.graph import (
    run_state as query_run_state,
    Actor,
    GraphProjection,
    GraphProjectionSnapshot,
    GraphRunOutcome,
    GraphCommandContext,
    project_active_lease_wait_plan,
    project_graph_completion_eligible,
    project_graph_outcome,
    project_graph_projection_snapshot,
    runtime_retry_is_allowed,
    execution_attempts_view,
    leases_view,
    node_states_view,
)
from orchestrator.graph import (
    TASK_BUILDER_PAUSED,
    TASK_REVISION_EXHAUSTED,
    TASK_UNIT_UNDECIDED,
    Clock,
    IdGenerator,
)
from orchestrator.workflow.events import GraphCheckWorkspaceObserved
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphProcessRegistry,
    GraphEventStore,
    GraphExecutionBudget,
    GraphExecutionBudgetExhaustedError,
    read_execution_budget_state,
    GraphRunLifecycleService,
    GraphReadModelUnavailable,
    MANAGED_LEASE_TTL_SECONDS,
    OutboxDispatcher,
    ProcessQuiescenceError,
    latest_workspace_owners,
    require_semantic_workspaces_settled,
    StaleProjectionError,
    build_graph_runtime,
    recover,
    reconcile_graph,
    reconcile_runtime,
    require_reliable_plan_qualification_for_run,
    seed_run,
    verified_reliable_plan_seed_config,
)
from orchestrator.runners import (
    get_graph_capable_agent_runner_types,
    is_graph_capable_configuration,
)
from orchestrator.workflow.errors import RunFinalizationError
from orchestrator.workflow.graph_finalization import GraphRunFinalizer

logger = logging.getLogger(__name__)

GRAPH_EXECUTION_BUDGET_EXHAUSTED = "graph_execution_budget_exhausted"


# How many times one drive_to_quiescence call will agent_died-recover the same
# node before conclusively giving up on it (revoke the lease, fail the node,
# `error_class="recovery_budget_exhausted"`) rather than trying again. Small on
# purpose: a transient orphaning cause (e.g. a one-off rejected submit)
# resolves on the first re-dispatch, while a persistent cause fails the same
# way every time — 3 attempts distinguishes the two without burning agent
# spend on a node the kernel will not bound itself (no max_attempts).
MAX_NODE_RECOVERIES_PER_NODE = 3

# Managed executions receive the shared runtime lease TTL because local model
# sessions can run for many minutes without emitting a callback. Wake one minute
# before the deadline so a live execution is renewed before ``schedule_tick``
# performs its expiry sweep.
MANAGED_LEASE_RENEWAL_LEAD_SECONDS = 60


def get_supported_graph_runner_types() -> frozenset[AgentRunnerType]:
    """Return runner types the graph carrier can dispatch to right now.

    Derived from each runner's declared capability at registration time
    (``agent_factory.register(..., graph_capable=True)``), not a
    hand-maintained list — see ``runners/agent_factory.py``.
    """
    return get_graph_capable_agent_runner_types()


class SystemClock:
    """Wall-clock time source for production graph runs (real lease expiry)."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class UuidIdGenerator:
    """Globally-unique id source for production graph runs.

    Event ids must be unique across driver invocations: the graph_outbox table
    is keyed by event_id, so a re-driven/resumed run that regenerated sequential
    ids would collide with already-stored outbox rows. UUIDs avoid that.
    """

    def next_id(self, prefix: str = "") -> str:
        return f"{prefix}-{uuid4().hex}"


async def apply_graph_cancel_until_terminal(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    reason: str | None = None,
    journal_max_bytes: int = 64 * 1024 * 1024,
) -> None:
    """Durably cancel graph runtime state before external callbacks can win."""
    controller = GraphController(
        session_factory,
        SystemClock(),
        UuidIdGenerator(),
        auto_dispatch=False,
        journal_max_bytes=journal_max_bytes,
    )
    del reason
    delay_seconds = 0.05

    for attempt in range(4):
        try:
            projection = await controller.read_projection(run_id)
        except GraphReadModelUnavailable:
            # Keep the accepted stop obligation blocked and visible. Its
            # durable pending intent continues fencing admission until repair.
            raise
        run_state = query_run_state(projection)
        if run_state in {"cancelled", "completed", "failed"}:
            return
        if run_state not in {"queued", "active", "paused", "cancelling"}:
            raise RuntimeError(
                f"graph cancel for {run_id} cannot apply from {run_state or 'unseeded'}"
            )

        position = await controller.current_position(run_id)
        if position == 0:
            raise RuntimeError(f"graph cancel for {run_id} has no canonical history")
        try:
            result = await controller.handle_command(
                run_id,
                position,
                "cancel",
                context=GraphCommandContext(
                    run_id=run_id,
                    current_graph_position=position,
                ),
            )
        except StaleProjectionError:
            continue
        except OperationalError as exc:
            if not is_retriable_sqlite_write_conflict(exc) or attempt == 3:
                raise
            await asyncio.sleep(delay_seconds)
            delay_seconds *= 2
            continue

        if any(
            event.event_type == "run_lifecycle_changed"
            and event.payload.get("to_state") == "cancelled"
            for event in result.events
        ):
            return
        if any(
            event.event_type == "command_rejected" and event.payload.get("command_type") == "cancel"
            for event in result.events
        ):
            latest = query_run_state(await controller.read_projection(run_id))
            if latest in {"cancelled", "completed", "failed"}:
                return
            raise RuntimeError(
                f"graph cancel for {run_id} rejected before terminal state: {latest}"
            )

    latest = query_run_state(await controller.read_projection(run_id))
    if latest not in {"cancelled", "completed", "failed"}:
        raise RuntimeError(f"graph cancel for {run_id} stayed nonterminal after retries: {latest}")


async def apply_graph_pause_after_quiescence(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
    *,
    reason: str = "graph_paused",
    error_detail: str | None = None,
    lifecycle_obligation_id: str | None = None,
    journal_max_bytes: int = 64 * 1024 * 1024,
) -> None:
    """Apply both graph pause transitions after the signal consumer quiesces writers."""
    controller = GraphController(
        session_factory,
        SystemClock(),
        UuidIdGenerator(),
        auto_dispatch=False,
        journal_max_bytes=journal_max_bytes,
    )
    delay_seconds = 0.05
    for attempt in range(4):
        projection = await controller.read_projection(run_id)
        state = query_run_state(projection)
        if state in {None, "draft", "queued"}:
            raise RuntimeError(f"graph pause for {run_id} has no active graph to pause: {state}")
        if state in {"paused", "completed", "failed", "cancelled"}:
            return
        if state not in {"active", "pausing"}:
            raise RuntimeError(f"graph pause for {run_id} has unsupported state: {state}")
        position = await controller.current_position(run_id)
        try:
            result = await controller.handle_command(
                run_id,
                position,
                "pause",
                {
                    "trigger": reason,
                    "error_detail": error_detail,
                    "lifecycle_obligation_id": lifecycle_obligation_id,
                },
                context=GraphCommandContext(
                    run_id=run_id,
                    current_graph_position=position,
                ),
            )
        except StaleProjectionError:
            continue
        except OperationalError as exc:
            if not is_retriable_sqlite_write_conflict(exc) or attempt == 3:
                raise
            await asyncio.sleep(delay_seconds)
            delay_seconds *= 2
            continue
        if any(
            event.event_type == "run_lifecycle_changed"
            and event.payload.get("to_state") == "paused"
            for event in result.events
        ):
            return
        if any(
            event.event_type == "command_rejected" and event.payload.get("command_type") == "pause"
            for event in result.events
        ):
            latest = query_run_state(await controller.read_projection(run_id))
            if latest in {"paused", "completed", "failed", "cancelled"}:
                return
    raise RuntimeError(f"graph pause for {run_id} did not converge after quiescence")


async def apply_graph_server_shutdown_pause(
    session_factory: async_sessionmaker[AsyncSession],
    create_service: Callable[[AsyncSession], Awaitable[Any]],
    run_id: str,
    *,
    journal_max_bytes: int = 64 * 1024 * 1024,
) -> None:
    """Fence a cancelled graph driver before recording a recoverable pause.

    Server shutdown cancels the driver task while a managed runner can still
    hold a graph lease.  Recording only the workflow-row pause leaves that
    lease active, and the next startup cannot distinguish a live runner from
    an orphan.  Revoke each active lease through the normal ``agent_died``
    command first, then enqueue a recoverable graph pause.  The caller must
    re-raise its original cancellation after this helper returns.
    """
    logger.warning("Graph shutdown: reconciling cancelled driver for run %s", run_id)
    controller = GraphController(
        session_factory,
        SystemClock(),
        UuidIdGenerator(),
        auto_dispatch=False,
        journal_max_bytes=journal_max_bytes,
    )

    # The driver task has already been cancelled, so no new local dispatch can
    # claim a lease.  Still retry stale heads because an in-flight callback may
    # have appended just before cancellation was delivered.
    for _attempt in range(4):
        try:
            async with session_factory() as session:
                store = GraphEventStore(session)
                projection, _, _ = await store.load_projection_with_tail(run_id)
                facts = await store.read_bounded_runtime_projection_facts(run_id)
            snapshot = project_graph_projection_snapshot(facts or [], projection=projection)
        except GraphReadModelUnavailable as exc:
            logger.warning(
                "Graph shutdown: cannot inspect leases for %s; requesting pause: %s",
                run_id,
                exc,
            )
            break

        active_leases = list(snapshot.active_leases.values())
        if not active_leases:
            break
        stale = False
        for lease in active_leases:
            lease_id = lease.get("lease_id")
            if not isinstance(lease_id, str):
                continue
            payload: dict[str, object] = {
                "lease_id": lease_id,
                "reason": "server_shutdown",
            }
            execution_id = lease.get("execution_id")
            if isinstance(execution_id, str) and execution_id:
                payload["execution_id"] = execution_id
            node_id = lease.get("node_id")
            max_attempts = (
                snapshot.node_max_attempts.get(node_id) if isinstance(node_id, str) else None
            )
            if isinstance(max_attempts, int):
                payload["max_attempts"] = max_attempts
            position = await controller.current_position(run_id)
            try:
                result = await controller.handle_command(
                    run_id,
                    position,
                    "agent_died",
                    payload,
                    context=GraphCommandContext(
                        run_id=run_id,
                        current_graph_position=position,
                    ),
                )
            except StaleProjectionError:
                stale = True
                break
            if any(event.event_type == "agent_died" for event in result.events):
                logger.info(
                    "Graph shutdown: revoked active lease %s for run %s (execution=%s)",
                    lease_id,
                    run_id,
                    execution_id or "none",
                )
        if not stale:
            # Re-read once to verify every active lease was actually revoked.
            continue
    else:
        logger.warning(
            "Graph shutdown: stale graph head prevented full lease reconciliation for %s", run_id
        )

    async with session_factory() as session:
        service = GraphRunLifecycleService(session)
        state = await service.lifecycle_view(run_id)
        if "pause" in state.available_actions:
            await service.pause_run(run_id, reason="server_shutdown")
            logger.info("Graph shutdown: stop requested for run %s", run_id)


async def _graph_seed_run_config(
    run_config: dict[str, Any],
    worktree_path: Path,
) -> dict[str, Any]:
    seed_config = dict(run_config)
    if not _should_read_dynamic_feature_spec(seed_config):
        return seed_config

    feature_spec_path = str(seed_config["feature_spec_path"])
    content = await asyncio.to_thread(_read_relative_text, worktree_path, feature_spec_path)
    if content is not None:
        seed_config["feature_spec_content"] = content
        seed_config["feature_spec_content_source"] = "worktree"
        return seed_config

    main_worktree = await asyncio.to_thread(resolve_main_worktree, worktree_path)
    if main_worktree is None:
        return seed_config
    content = await asyncio.to_thread(_read_relative_text, main_worktree, feature_spec_path)
    if content is not None:
        seed_config["feature_spec_content"] = content
        seed_config["feature_spec_content_source"] = "main_worktree_fallback"
    return seed_config


def _should_read_dynamic_feature_spec(run_config: dict[str, Any]) -> bool:
    feature_spec_path = run_config.get("feature_spec_path")
    if not isinstance(feature_spec_path, str) or not feature_spec_path.strip():
        return False
    feature_spec_content = run_config.get("feature_spec_content")
    return not isinstance(feature_spec_content, str) or not feature_spec_content.strip()


def _read_relative_text(root: Path, relative_path: str) -> str | None:
    requested = Path(relative_path)
    if requested.is_absolute() or ".." in requested.parts:
        return None
    root_resolved = root.resolve()
    candidate = (root_resolved / requested).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    try:
        return candidate.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


class GraphLoopController(Protocol):
    async def current_position(self, run_id: str) -> int: ...

    async def read_projection(self, run_id: str) -> GraphProjection: ...

    async def handle_command(
        self,
        run_id: str,
        expected_position: int,
        command_type: str,
        payload: dict[str, object] | None = None,
        *,
        context: GraphCommandContext | None = None,
    ) -> Any: ...


class GraphLoopDispatcher(Protocol):
    async def dispatch_pending(
        self,
        *,
        run_id: str | None = None,
        allowed_kinds: frozenset[str] | None = None,
    ) -> Any: ...

    async def earliest_pending_retry_at(self, *, run_id: str | None = None) -> datetime | None: ...


class GraphLoopExecutor(Protocol):
    def is_running(self, execution_id: str) -> bool: ...

    def can_heartbeat(self, execution_id: str) -> bool: ...

    async def wait_for_all(
        self,
        *,
        timeout_seconds: float | None = None,
        active_execution_ids: set[str] | None = None,
    ) -> None: ...


async def _drive_with_transient_retries(
    operation: Callable[[], Awaitable[Any]],
    *,
    attempts: int = 3,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Any:
    delay_seconds = 0.05
    for attempt in range(attempts):
        try:
            return await operation()
        except OperationalError as exc:
            if not is_retriable_sqlite_write_conflict(exc) or attempt == attempts - 1:
                raise
            await sleep(delay_seconds)
            delay_seconds *= 2
    raise AssertionError("unreachable")  # pragma: no cover


class GraphRunDriver:
    """Self-advancing production loop for graph-mode runs."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        create_service: Callable[[AsyncSession], Awaitable[Any]],
        *,
        clock: Clock | None = None,
        id_gen: IdGenerator | None = None,
        runtime_builder: Callable[..., tuple[GraphController, GraphDispatchExecutor]] | None = None,
        dispatcher_factory: Callable[
            [async_sessionmaker[AsyncSession], GraphDispatchExecutor, Clock],
            OutboxDispatcher,
        ]
        | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        on_agent_output: Callable[[GraphDispatchContext, list[str]], Awaitable[None]] | None = None,
        on_agent_usage: Callable[[GraphDispatchContext, Any], Awaitable[None]] | None = None,
        artifact_stores: ArtifactStoreResolver | None = None,
        process_registry: GraphProcessRegistry | None = None,
        journal_max_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock or SystemClock()
        self._id_gen = id_gen or UuidIdGenerator()
        self._runtime_builder = runtime_builder or build_graph_runtime
        self._dispatcher_factory = dispatcher_factory or OutboxDispatcher
        self._sleep = sleep
        self._on_agent_output = on_agent_output
        self._on_agent_usage = on_agent_usage
        self._artifact_stores = artifact_stores or ArtifactStoreResolver(ArtifactRootResolver())
        self._process_registry = process_registry
        self._journal_max_bytes = journal_max_bytes

    async def run(self, run_id: str) -> GraphRunOutcome:
        run = await self._get_run(run_id)
        if run.agent_runner_type == AgentRunnerType.RETIRED:
            return GraphRunOutcome(
                run_id=run_id,
                run_state=None,
                completed=False,
                blocked_reason=(
                    "Graph execution requires an active runner; unsupported runner 'retired'."
                ),
            )
        initial_graph_state = await self._read_run_state(run_id)
        resume_graph_after_recovery = initial_graph_state == "resuming"
        if initial_graph_state == "completed":
            try:
                await self.reconcile_semantic_workspaces(run_id)
                await self._ensure_finalization_receipt(run_id)
            except (RunFinalizationError, ProcessQuiescenceError) as exc:
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state="completed",
                    completed=False,
                    blocked_reason=str(exc),
                )
            return GraphRunOutcome(run_id=run_id, run_state="completed", completed=True)
        if initial_graph_state in {"failed", "cancelled", "paused", "pausing", "cancelling"}:
            return GraphRunOutcome(
                run_id=run_id,
                run_state=initial_graph_state,
                completed=False,
                blocked_reason=f"graph lifecycle is {initial_graph_state}",
            )

        try:
            execution_budget = (
                GraphExecutionBudget.model_validate(run.config["graph_execution_budget"])
                if "graph_execution_budget" in run.config
                else None
            )
        except ValueError as exc:
            message = f"invalid graph_execution_budget: {exc}"
            await self._apply_pause(run_id, "graph_execution_budget_invalid", message)
            return GraphRunOutcome(
                run_id=run_id,
                run_state=None,
                completed=False,
                blocked_reason=message,
            )

        if not run.worktree_path:
            await self._apply_pause(run_id, "graph_worktree_missing", "Graph run has no worktree")
            return GraphRunOutcome(
                run_id=run_id,
                run_state=None,
                completed=False,
                blocked_reason="Graph run has no worktree",
            )
        if run.agent_runner_type is None:
            await self._apply_pause(
                run_id,
                "graph_runner_missing",
                "Graph run has no agent runner type",
            )
            return GraphRunOutcome(
                run_id=run_id,
                run_state=None,
                completed=False,
                blocked_reason="Graph run has no agent runner type",
            )
        if not is_graph_capable_configuration(
            run.agent_runner_type,
            run.agent_runner_config,
        ):
            if run.agent_runner_type == AgentRunnerType.CLI_SUBPROCESS:
                command = run.agent_runner_config.get("command", "claude")
                message = (
                    f"CLI command {command!r} with these arguments cannot attach the "
                    "per-execution graph tools. Select Claude CLI or Codex CLI in exec mode."
                )
            else:
                supported = ", ".join(sorted(r.value for r in get_supported_graph_runner_types()))
                message = (
                    f"Graph execution has unsupported runner '{run.agent_runner_type.value}'. "
                    f"Supported runners: {supported}."
                )
            await self._apply_pause(run_id, "graph_runner_unsupported", message)
            return GraphRunOutcome(
                run_id=run_id,
                run_state=None,
                completed=False,
                blocked_reason=message,
            )

        reliable_plan_facts = None
        if "reliable_plan_skeleton_id" in run.config:
            try:
                async with self._session_factory() as session:
                    reliable_plan_facts = await require_reliable_plan_qualification_for_run(
                        session,
                        run_id=run_id,
                        run_config=run.config,
                        selected_runner_type=run.agent_runner_type.value,
                    )
            except ValueError as exc:
                message = f"Reliable-plan authorization rejected: {exc}"
                await self._apply_pause(run_id, "reliable_plan_unauthorized", message)
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=None,
                    completed=False,
                    blocked_reason=message,
                )

        controller_position = await self._current_position(run_id)
        is_fresh = controller_position == 0
        if controller_position == 0:
            if run.routine_embedded is None:
                await self._apply_pause(
                    run_id,
                    "graph_routine_missing",
                    "Graph run has no embedded routine",
                )
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=None,
                    completed=False,
                    blocked_reason="Graph run has no embedded routine",
                )
            try:
                routine = RoutineConfig.model_validate(run.routine_embedded)
            except ValueError as exc:
                message = f"invalid saved graph routine: {exc}"
                await self._apply_pause(run_id, "graph_routine_invalid", message)
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=None,
                    completed=False,
                    blocked_reason=message,
                )
            task_units = run.config.get("task_units", False)
            if not isinstance(task_units, bool):
                message = "invalid task_units: must be true or false"
                await self._apply_pause(run_id, "graph_routine_invalid", message)
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=None,
                    completed=False,
                    blocked_reason=message,
                )
            seed_run_config = await _graph_seed_run_config(
                run.config,
                Path(run.worktree_path),
            )
            if reliable_plan_facts is not None:
                seed_run_config = verified_reliable_plan_seed_config(
                    seed_run_config,
                    reliable_plan_facts,
                    selected_runner_type=run.agent_runner_type.value,
                )
            try:
                await GraphRunFinalizer(self._session_factory).ensure_initial_baseline(run_id)
            except RunFinalizationError as exc:
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=None,
                    completed=False,
                    blocked_reason=str(exc),
                )
            try:
                await seed_run(
                    self._session_factory,
                    routine,
                    run_id=run_id,
                    clock=self._clock,
                    id_gen=self._id_gen,
                    source_path=run.routine_path,
                    source_ref=run.routine_commit,
                    run_config=seed_run_config,
                    journal_max_bytes=self._journal_max_bytes,
                    task_units=task_units,
                )
            except ValueError as exc:
                message = f"invalid saved graph routine: {exc}"
                await self._apply_pause(run_id, "graph_routine_invalid", message)
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=None,
                    completed=False,
                    blocked_reason=message,
                )
            await self._bootstrap_graph_lifecycle(run_id)
        elif initial_graph_state in {None, "draft", "queued"}:
            # A crash may land after seed or accept_run but before start.
            # The accepted RUN_START obligation re-arms this same driver;
            # finish the legal graph transition before scheduling work.
            await self._bootstrap_graph_lifecycle(run_id)

        main_worktree = await asyncio.to_thread(resolve_main_worktree, Path(run.worktree_path))
        if main_worktree is None:
            raise ValueError("cannot resolve main project root for graph run")
        runtime_kwargs: dict[str, Any] = {
            "worktree_path": Path(run.worktree_path),
            "runner_type": run.agent_runner_type,
            "runner_config": run.agent_runner_config,
            "artifact_store": await self._artifact_stores.for_run(run),
        }
        if self._on_agent_output is not None:
            runtime_kwargs["on_agent_output"] = self._on_agent_output
        if self._on_agent_usage is not None:
            runtime_kwargs["on_agent_usage"] = self._on_agent_usage
        if self._process_registry is not None:
            runtime_kwargs["process_registry"] = self._process_registry
        controller, executor = self._runtime_builder(
            self._session_factory,
            self._clock,
            self._id_gen,
            **runtime_kwargs,
        )
        dispatcher = self._dispatcher_factory(self._session_factory, executor, self._clock)

        # Recover in-flight side effects only when RESUMING an already-seeded run
        # (re-armed after a restart / recoverable pause). A freshly seeded run
        # has nothing in flight, so recovery is skipped. Defer agent dispatch
        # until durable managed ownership is reconciled on THIS executor.
        # Recovery is an ownership boundary: if it fails, the drive loop must
        # not infer a missing callback and revoke a managed lease before its
        # worktree has been recovered.
        if not is_fresh:
            try:
                logger.info("GraphRunDriver: recovery starting for %s", run_id)
                # A finalized attempt can still own a semantic checkout. Its
                # cleanup may have spawned Git before the previous server died,
                # so prove or retain that ownership before any outbox effect.
                await executor.reconcile_semantic_workspaces(run_id, wait_for_check_exit=True)
                report = await recover(
                    self._session_factory, dispatcher, run_id=run_id, defer_agent_dispatch=True
                )
                logger.info("GraphRunDriver: outbox recovery complete for %s", run_id)
                await reconcile_graph(controller, run_id=run_id)
                logger.info("GraphRunDriver: graph reconciliation complete for %s", run_id)
                await reconcile_runtime(controller, executor, report, dispatcher)
                logger.info("GraphRunDriver: runtime reconciliation complete for %s", run_id)
            except ProcessQuiescenceError as exc:
                # The replacement executor cannot infer writer exit from an
                # empty local task registry. Do not let schedule_tick or the
                # orphan-lease path grant another writer after this failure.
                logger.warning(
                    "GraphRunDriver: previous writer for %s is not quiescent: %s",
                    run_id,
                    exc,
                )
                await self._record_writer_quiescence_failure(run_id, str(exc))
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=query_run_state(await controller.read_projection(run_id)),
                    completed=False,
                    blocked_reason=str(exc),
                )
            except Exception as exc:
                logger.exception(
                    "GraphRunDriver: recovery for %s failed; refusing to resume dispatch", run_id
                )
                await self._apply_pause(run_id, "graph_recovery_failed", str(exc))
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=query_run_state(await controller.read_projection(run_id)),
                    completed=False,
                    blocked_reason=str(exc),
                )

        if resume_graph_after_recovery:
            # The workflow mirror has already accepted RESUME, but graph state
            # remains paused until durable outbox/runtime recovery has had its
            # opportunity to restore or revoke old execution authority.
            await self._resume_graph_lifecycle_after_recovery(run_id)

        # Worktree-isolation guard: snapshot the repo's MAIN worktree dirty set
        # before driving, so any path the run leaks into it (an agent escaping its
        # worktree) is flagged immediately rather than discovered later via failing
        # tests. See git/contamination.py and the repos-symlink contamination note.
        before_dirty: set[str] = (
            await asyncio.to_thread(dirty_paths, main_worktree) if main_worktree else set()
        )

        async def _still_active() -> bool:
            if await self._read_run_state(run_id) != "active":
                return False
            from orchestrator.graph_runtime import has_pending_graph_stop

            async with self._session_factory() as session:
                if await has_pending_graph_stop(session, run_id):
                    return False
            # Clarification PAUSE is owned by the signal consumer. Stop the
            # graph loop as soon as its durable lifecycle intent exists.
            return not await self._has_pending_clarification_lifecycle(run_id)

        try:
            outcome = await _drive_with_transient_retries(
                lambda: self.drive_to_quiescence(
                    run_id,
                    controller=controller,
                    dispatcher=dispatcher,
                    executor=executor,
                    read_projection=self._read_projection,
                    should_continue=_still_active,
                    prime_dispatch_before_schedule=not is_fresh,
                    execution_budget=execution_budget,
                )
            )
        except asyncio.CancelledError:
            raise
        except GraphReadModelUnavailable as exc:
            # A runtime projection checkpoint can be repaired by maintenance,
            # but the driver must not compensate by replaying an unbounded
            # authority stream on an ordinary execution turn.
            logger.warning("GraphRunDriver: bounded read unavailable for %s: %s", run_id, exc)
            await self._apply_pause(run_id, "graph_read_model_unavailable", str(exc))
            return GraphRunOutcome(
                run_id=run_id,
                run_state=None,
                completed=False,
                blocked_reason=str(exc),
            )
        except Exception as exc:
            # Preserve crash intent durably so the consumer can quiesce the
            # owner and apply the graph pause. Re-raise for supervision logs.
            logger.exception("GraphRunDriver: drive loop for %s crashed; pausing run", run_id)
            await self._apply_pause(run_id, "graph_driver_crashed", str(exc))
            raise
        # Graph lifecycle and finalization receipts are the sole outcome owners.
        if await self._read_run_state(run_id) in {"active", "completed"}:
            if not outcome.completed and outcome.run_state == "active":
                blocked_projection = await self._read_projection(run_id)
                denied_dependencies = sorted(
                    f"{node_id}: {reason}"
                    for node_id, reason in blocked_projection.node_deferral_reasons.items()
                    if reason.startswith("authority_not_granted:")
                )
                if denied_dependencies:
                    # The denied authority record remains durable, but its
                    # dependent work can never run. Once every viable branch
                    # has been driven, conclude the graph and workflow instead
                    # of leaving a resumable row that immediately re-blocks.
                    reason = "authority denied; downstream blocked: " + ", ".join(
                        denied_dependencies[:3]
                    )
                    await self._handle_command_at_head(
                        controller, run_id, "fail", {"reason": reason}
                    )
                    terminal_projection = await self._read_projection(run_id)
                    outcome = (
                        GraphRunOutcome(
                            run_id=run_id,
                            run_state="failed",
                            completed=False,
                            blocked_reason=reason,
                        )
                        if terminal_projection.run_state == "failed"
                        else project_graph_outcome(run_id, terminal_projection)
                    )
            if outcome.completed:
                try:
                    # A released lease may still have a local semantic cleanup
                    # owner. Join it before finalization can touch Git.
                    await executor.wait_for_all()
                    await self._ensure_finalization_receipt(run_id)
                except RunFinalizationError as exc:
                    reason = str(exc)
                    outcome = GraphRunOutcome(
                        run_id=run_id,
                        run_state=outcome.run_state,
                        completed=False,
                        blocked_reason=reason,
                    )
            elif outcome.blocked_reason and outcome.blocked_reason.startswith(
                f"{GRAPH_EXECUTION_BUDGET_EXHAUSTED}:"
            ):
                await self._apply_pause(
                    run_id,
                    GRAPH_EXECUTION_BUDGET_EXHAUSTED,
                    outcome.blocked_reason,
                )
            elif outcome.blocked_reason and outcome.blocked_reason.startswith(
                f"{TASK_REVISION_EXHAUSTED}:"
            ):
                # A task unit spent its revisions: the operator extends it,
                # accepts its candidate, or cancels the run.
                await self._apply_pause(run_id, TASK_REVISION_EXHAUSTED, outcome.blocked_reason)
            elif outcome.blocked_reason and outcome.blocked_reason.startswith(
                f"{TASK_UNIT_UNDECIDED}:"
            ):
                # A kernel defect, not an operator decision: the unit's members
                # all delivered and nothing decided it (invariant I3). Stop the
                # run under its own reason instead of a generic quiescence.
                logger.error(
                    "GraphRunDriver: run %s violates task-unit invariant I3: %s",
                    run_id,
                    outcome.blocked_reason,
                )
                await self._apply_pause(run_id, TASK_UNIT_UNDECIDED, outcome.blocked_reason)
            else:
                # A clarification callback commits its pending action and
                # PAUSE signal atomically. The driver can reach quiescence
                # before the signal consumer applies that pause; do not race
                # it with a direct graph_blocked transition. This also covers
                # a fast answer where the action has cleared but the durable
                # PAUSE -> RESUME pair is still waiting in FIFO order.
                if not await self._has_pending_clarification_lifecycle(run_id):
                    reason = (
                        TASK_BUILDER_PAUSED
                        if (outcome.blocked_reason or "").startswith(f"{TASK_BUILDER_PAUSED}:")
                        else "graph_blocked"
                    )
                    await self._apply_pause(run_id, reason, outcome.blocked_reason)

        leaked = find_leaked_paths(
            before_dirty, await asyncio.to_thread(dirty_paths, main_worktree)
        )
        if leaked:
            logger.error(
                "GraphRunDriver: run %s leaked %d path(s) into the repo main "
                "worktree %s: %s — worktree-isolation breach; investigate before "
                "trusting main",
                run_id,
                len(leaked),
                main_worktree,
                sorted(leaked)[:20],
            )
        return outcome

    async def reconcile_semantic_workspaces(self, run_id: str) -> None:
        """Recover owned workspaces before lifecycle or Git effects."""
        workspaces = await latest_workspace_owners(self._session_factory, run_id)
        if not workspaces:
            return
        if any(
            event.state != "workspace_ready" and not isinstance(event, GraphCheckWorkspaceObserved)
            for event in workspaces
        ):
            await require_semantic_workspaces_settled(
                self._session_factory, run_id, now=self._clock.now
            )
        run = await self._get_run(run_id)
        if not run.worktree_path or run.agent_runner_type is None:
            raise ProcessQuiescenceError("semantic workspace owner has no worktree or runner")
        try:
            artifact_store = await self._artifact_stores.for_run(run)
        except ArtifactRootResolutionError as exc:
            raise ProcessQuiescenceError("semantic workspace artifact root is unavailable") from exc
        runtime_kwargs: dict[str, Any] = {
            "worktree_path": Path(run.worktree_path),
            "runner_type": run.agent_runner_type,
            "runner_config": run.agent_runner_config,
            "artifact_store": artifact_store,
        }
        if self._process_registry is not None:
            runtime_kwargs["process_registry"] = self._process_registry
        _controller, executor = self._runtime_builder(
            self._session_factory, self._clock, self._id_gen, **runtime_kwargs
        )
        await executor.reconcile_semantic_workspaces(run_id)
        await require_semantic_workspaces_settled(
            self._session_factory, run_id, now=self._clock.now
        )

    async def quiesce_run(
        self,
        run_id: str,
        reason: str,
        retry_after_recovery: bool,
    ) -> None:
        """Drain only recovery/snapshot effects after exact runner cancellation."""
        await self.reconcile_semantic_workspaces(run_id)
        run = await self._get_run(run_id)
        if not run.worktree_path or run.agent_runner_type is None:
            raise ValueError("graph lifecycle quiescence requires a worktree and runner")
        try:
            artifact_store = await self._artifact_stores.for_run(run)
        except ArtifactRootResolutionError:
            # A historical run can outlive its repository. The signal consumer
            # has already fenced admission and quiesced process ownership. If
            # no graph lease or outbox effect remains, there is nothing for an
            # artifact-backed executor to drain before applying the pause.
            async with self._session_factory() as session:
                projection, _, _ = await GraphEventStore(session).load_projection_with_tail(
                    run_id, persist_checkpoint=False
                )
                active_leases = any(
                    lease.state == "active" for lease in leases_view(projection).values()
                )
                attempts = execution_attempts_view(projection)
                unsettled_attempts = any(
                    attempt.state not in {"recovered", "finalized"} for attempt in attempts.values()
                )
                cancelled_without_attempt = any(
                    lease.state == "revoked"
                    and node_states_view(projection).get(lease.node_id or "") == "cancelled"
                    and lease.execution_id not in attempts
                    for lease in leases_view(projection).values()
                )
                unresolved_effect = await session.scalar(
                    select(GraphOutboxModel.outbox_id)
                    .where(
                        GraphOutboxModel.run_id == run_id,
                        GraphOutboxModel.status != "completed",
                    )
                    .limit(1)
                )
            if (
                active_leases
                or unsettled_attempts
                or cancelled_without_attempt
                or unresolved_effect is not None
            ):
                raise
            logger.warning(
                "GraphRunDriver: run %s has no project root; quiescence has no "
                "active leases or unresolved effects",
                run_id,
            )
            return
        runtime_kwargs: dict[str, Any] = {
            "worktree_path": Path(run.worktree_path),
            "runner_type": run.agent_runner_type,
            "runner_config": run.agent_runner_config,
            "artifact_store": artifact_store,
        }
        if self._on_agent_output is not None:
            runtime_kwargs["on_agent_output"] = self._on_agent_output
        if self._on_agent_usage is not None:
            runtime_kwargs["on_agent_usage"] = self._on_agent_usage
        if self._process_registry is not None:
            runtime_kwargs["process_registry"] = self._process_registry
        _controller, executor = self._runtime_builder(
            self._session_factory,
            self._clock,
            self._id_gen,
            **runtime_kwargs,
        )
        dispatcher = self._dispatcher_factory(self._session_factory, executor, self._clock)
        await executor.reconcile_semantic_workspaces(run_id)
        await executor.request_run_quiescence_recovery(
            run_id,
            reason,
            retry_after_recovery,
        )
        allowed_kinds = frozenset(
            {"runner_close", "runner_recovery", "snapshot_publish", "snapshot_cleanup"}
        )
        for _attempt in range(8):
            completed = await dispatcher.dispatch_pending(
                run_id=run_id,
                allowed_kinds=allowed_kinds,
            )
            if not completed:
                return
        raise RuntimeError(f"graph lifecycle quiescence did not converge for run {run_id}")

    async def _handle_command_at_head(
        self,
        controller: GraphLoopController,
        run_id: str,
        command_type: str,
        payload: dict[str, object] | None = None,
        *,
        attempts: int = 5,
        actor: Actor | None = None,
    ) -> Any:
        """Issue a driver command at the current event-log head, retrying stale races.

        The loop reads the head position and then appends, while agent REST
        callbacks append concurrently — so the read position can be stale by
        the time the command lands (UNIQUE violation on events_v2 surfaced as
        StaleProjectionError). The loop's own commands (schedule_tick,
        complete) are safe to re-issue at the new head, so re-read and retry
        instead of letting the race kill the driver.
        """
        delay_seconds = 0.01
        for attempt in range(attempts):
            position = await controller.current_position(run_id)
            try:
                return await controller.handle_command(
                    run_id,
                    position,
                    command_type,
                    payload,
                    context=GraphCommandContext(
                        run_id=run_id,
                        current_graph_position=position,
                        actor=actor,
                    ),
                )
            except (OperationalError, StaleProjectionError) as exc:
                if not isinstance(
                    exc, StaleProjectionError
                ) and not is_retriable_sqlite_write_conflict(exc):
                    raise
                if attempt == attempts - 1:
                    raise
                await asyncio.sleep(delay_seconds)
                delay_seconds *= 2
        raise AssertionError("unreachable")  # pragma: no cover

    async def drive_to_quiescence(
        self,
        run_id: str,
        *,
        controller: GraphLoopController,
        dispatcher: GraphLoopDispatcher,
        executor: GraphLoopExecutor,
        read_projection: Callable[[str], Awaitable[GraphProjectionSnapshot]],
        should_continue: Callable[[], Awaitable[bool]] | None = None,
        prime_dispatch_before_schedule: bool = False,
        execution_budget: GraphExecutionBudget | None = None,
    ) -> GraphRunOutcome:
        previous_position: int | None = None
        # Lease ids the driver has already attempted to revoke via a
        # synthesized agent_died during this call. Bounds the recovery below:
        # a lease that the kernel refuses to revoke (command_rejected, or a
        # race that already resolved it) is never retried, so this loop
        # cannot live-lock on one stuck lease even if state never changes.
        recovered_lease_ids: set[str] = set()
        # Canonical `runtime_retry_scheduled` projection facts bound retries
        # across loop turns, driver replacement and process restart. This local
        # set only prevents repeating a terminal disposition if a test adapter
        # or stale view continues to show the same node during this invocation.
        # Nodes the driver has terminally revoked (recovery_exhausted=True)
        # during this drive call. A kernel or fake that hands out a fresh
        # lease_id for the same node after the terminal command must not be
        # re-recovered — the node is already concluded, and re-acting on it
        # would spin the loop issuing terminal commands forever.
        concluded_node_ids: set[str] = set()
        # A resumed run can have a ready node whose previous execution still
        # has a durable runner-recovery request.  schedule_tick deliberately
        # refuses to advance while that recovery is pending.  Deliver the
        # recovery outbox tranche once before the first schedule tick so its
        # completion can make the retry schedulable; the ordinary dispatch
        # pass below then delivers the resulting agent-dispatch intent.  Limit
        # this priming pass to recovery: a failed/reopened run may still have
        # stale agent-dispatch rows that must not revive revoked leases. This
        # is one-shot per driver invocation and recovery delivery is idempotent.
        prime_dispatch = prime_dispatch_before_schedule
        while True:
            # Stop driving if the run was cancelled/paused/failed externally, so
            # an operator action (or a failed bridge) halts the agent-dispatch
            # loop instead of retrying dead agents indefinitely.
            if should_continue is not None and not await should_continue():
                stopped_projection = await read_projection(run_id)
                stopped_outcome = project_graph_outcome(run_id, stopped_projection)
                if (
                    stopped_projection.run_state == "active"
                    and stopped_projection.ready_nodes
                    and not stopped_projection.active_leases
                ):
                    async with self._session_factory() as session:
                        accounting = await GraphEventStore(session).run_effort_accounting(run_id)
                    if (
                        accounting.remaining_run_allowance == 0
                        and accounting.runner_start_limit is not None
                    ):
                        return GraphRunOutcome(
                            run_id=run_id,
                            run_state=stopped_projection.run_state,
                            completed=False,
                            blocked_reason=f"{GRAPH_EXECUTION_BUDGET_EXHAUSTED}: runner starts {accounting.runner_execution_count}/{accounting.runner_start_limit}",
                        )
                return stopped_outcome
            if prime_dispatch:
                await dispatcher.dispatch_pending(
                    run_id=run_id,
                    allowed_kinds=frozenset({"runner_recovery"}),
                )
                prime_dispatch = False
            clock = getattr(self, "_clock", None) or getattr(controller, "_clock", SystemClock())
            preflight_projection = await read_projection(run_id)
            # A durable expiry/rejection stop is stronger than ready-node
            # status. Reopening or replacing the driver cannot reset it.
            budget_reason = None
            current_budget = None
            if execution_budget is not None:
                async with self._session_factory() as budget_session:
                    try:
                        current_budget = await read_execution_budget_state(
                            budget_session,
                            run_id,
                            now=clock.now(),
                        )
                        budget_reason = (
                            current_budget.block_reason(now=clock.now())
                            if current_budget is not None
                            else None
                        )
                    except GraphExecutionBudgetExhaustedError as exc:
                        budget_reason = str(exc)
            if budget_reason is not None and not preflight_projection.active_leases:
                return GraphRunOutcome(
                    run_id=run_id,
                    run_state=preflight_projection.run_state,
                    completed=False,
                    blocked_reason=budget_reason,
                )
            if (
                not preflight_projection.active_leases
                and preflight_projection.ready_nodes
                and not (current_budget is not None and current_budget.ordinary_start_ceiling)
            ):
                async with self._session_factory() as session:
                    accounting = await GraphEventStore(session).run_effort_accounting(run_id)
                runner_start_limit = (
                    execution_budget.max_runner_starts
                    if execution_budget is not None
                    else accounting.runner_start_limit
                )
                if (
                    runner_start_limit is not None
                    and accounting.runner_execution_count >= runner_start_limit
                ):
                    return GraphRunOutcome(
                        run_id=run_id,
                        run_state=preflight_projection.run_state,
                        completed=False,
                        blocked_reason=(
                            f"{GRAPH_EXECUTION_BUDGET_EXHAUSTED}: runner starts "
                            f"{accounting.runner_execution_count}/"
                            f"{runner_start_limit}"
                        ),
                    )
            # Renew live executions from a fresh projection before scheduling.
            # The kernel's schedule tick expires leases first, so doing this
            # after the tick loses a boundary race even when the runner is
            # demonstrably alive.  A successful heartbeat changes the graph
            # head; re-read on the next loop before issuing any schedule tick.
            if await _renew_running_leases_near_expiry(
                run_id,
                controller,
                executor,
                preflight_projection,
                clock.now(),
            ):
                previous_position = None
                continue
            # The dispatch executor serializes all run work against one shared
            # worktree. Do not issue another lease while that owner is active:
            # the second runner would wait behind the lock without a physical
            # owner eligible to renew its TTL.
            max_new_grants = 0 if preflight_projection.active_leases else 1
            await self._handle_command_at_head(
                controller,
                run_id,
                "schedule_tick",
                {
                    # 3600, not 300: the kernel's expiry sweep races the driver's
                    # renewal pass, and under projection-replay load (large event
                    # logs) renewals slip past a 5-minute TTL — four finished W3
                    # verifications were discarded as callback_rejected_stale on
                    # 2026-07-05 before this was widened. Long-running verifier
                    # sessions legitimately exceed 300s; orphan detection is
                    # handled by executor liveness, not lease expiry.
                    "lease_seconds": MANAGED_LEASE_TTL_SECONDS,
                    "max_grants": max_new_grants,
                    "base_snapshot_id": "routine-snapshot",
                },
            )
            if should_continue is not None and not await should_continue():
                return project_graph_outcome(run_id, await read_projection(run_id))
            logger.info("GraphRunDriver: dispatch pass starting for %s", run_id)
            await dispatcher.dispatch_pending(run_id=run_id)
            logger.info("GraphRunDriver: dispatch pass complete for %s", run_id)
            wait_projection = await read_projection(run_id)
            wait_plan = project_active_lease_wait_plan(
                wait_projection,
                clock.now(),
                renewal_lead_seconds=MANAGED_LEASE_RENEWAL_LEAD_SECONDS,
            )
            logger.info(
                "GraphRunDriver: waiting for %s execution(s) on %s (timeout=%s)",
                len(wait_plan.execution_ids),
                run_id,
                wait_plan.timeout_seconds,
            )
            await executor.wait_for_all(
                timeout_seconds=wait_plan.timeout_seconds,
                active_execution_ids=wait_plan.execution_ids,
            )
            logger.info("GraphRunDriver: execution wait complete for %s", run_id)
            projection = await read_projection(run_id)
            if await _renew_running_leases_near_expiry(
                run_id,
                controller,
                executor,
                projection,
                clock.now(),
            ):
                previous_position = None
                continue
            # Recover disappeared executions immediately after the dispatch /
            # wait pass.  Do not make this conditional on a stable graph head:
            # a concurrently-ready node can emit a fresh ``node_deferred`` on
            # every schedule tick while these leases hold its resources.  Those
            # deferrals advance the head forever even though the leased work has
            # no live executor, so the older no-progress-only recovery path
            # classified the run graph_blocked after a resume.
            next_retry_at = await dispatcher.earliest_pending_retry_at(run_id=run_id)
            now = clock.now()
            if next_retry_at is not None:
                next_retry_at = _align_datetime_timezone(next_retry_at, now)
            pending_retry = next_retry_at is not None and next_retry_at > now
            if not pending_retry and await _recover_orphaned_active_leases(
                run_id,
                controller,
                executor,
                projection,
                recovered_lease_ids,
                concluded_node_ids,
                orphan_states=frozenset({"leased"}),
            ):
                previous_position = None
                continue
            if (
                not projection.ready_nodes
                and not projection.active_leases
                and not projection.schedulable_nodes
            ):
                # A managed runner finalization can append cleanup intents while
                # the dispatcher is delivering its agent-dispatch row.  SQLite's
                # read transaction for that delivery may not observe those new
                # rows until the next dispatch pass; drain them before deciding
                # that the graph is quiescent or attempting final completion.
                await dispatcher.dispatch_pending(run_id=run_id)
                projection = await read_projection(run_id)
                canonical_state = query_run_state(await controller.read_projection(run_id))
                if canonical_state == "active" and (
                    project_graph_completion_eligible(projection)
                    or projection.run_state == "completed"
                ):
                    await self._handle_command_at_head(controller, run_id, "complete")
                    projection = await read_projection(run_id)
                elif projection.run_state == "active":
                    await self._handle_command_at_head(
                        controller,
                        run_id,
                        "reconcile",
                    )
                    projection = await read_projection(run_id)
                    if (
                        projection.ready_nodes
                        or projection.active_leases
                        or projection.schedulable_nodes
                    ):
                        previous_position = None
                        continue
                # Reconciliation may accept the last required result and
                # make the snapshot complete. Commit the canonical lifecycle
                # command before reporting completion in that same pass.
                if query_run_state(await controller.read_projection(run_id)) == "active" and (
                    project_graph_completion_eligible(projection)
                    or projection.run_state == "completed"
                ):
                    await self._handle_command_at_head(controller, run_id, "complete")
                    projection = await read_projection(run_id)
                outcome = project_graph_outcome(run_id, projection)
                if (
                    outcome.completed
                    and query_run_state(await controller.read_projection(run_id)) != "completed"
                ):
                    return GraphRunOutcome(
                        run_id=run_id,
                        run_state="active",
                        completed=False,
                        blocked_reason="graph completion command was not accepted",
                    )
                return outcome
            # No-progress guard: compare the event-log head AFTER the loop has
            # finished its schedule/dispatch/wait/read/renew/quiescence pass.
            # wait_for_all() blocks while an agent is genuinely running, so
            # reaching here with the same head position means a dispatched
            # execution finished without producing a callback or agent_died,
            # leaving a lease held with nothing schedulable. Before giving up,
            # try to recover any such orphaned lease ourselves (emit
            # agent_died so the kernel revokes it and reschedules the node)
            # rather than pausing the run graph_blocked with a lease that will
            # only be revoked if an operator manually resumes it later. Only
            # return blocked once recovery has nothing left to try.
            position = await controller.current_position(run_id)
            if position == previous_position:
                if pending_retry:
                    assert next_retry_at is not None
                    await self._sleep((next_retry_at - now).total_seconds())
                    previous_position = None
                    continue
                if await _recover_orphaned_active_leases(
                    run_id,
                    controller,
                    executor,
                    projection,
                    recovered_lease_ids,
                    concluded_node_ids,
                ):
                    previous_position = None
                    continue
                if not projection.active_leases:
                    for node_id in projection.ready_nodes:
                        reason = projection.node_deferral_reasons.get(node_id, "")
                        if reason.startswith(f"{GRAPH_EXECUTION_BUDGET_EXHAUSTED}:"):
                            return GraphRunOutcome(
                                run_id=run_id,
                                run_state=projection.run_state,
                                completed=False,
                                blocked_reason=reason,
                            )
                return project_graph_outcome(run_id, projection)
            previous_position = position

    async def _bootstrap_graph_lifecycle(self, run_id: str) -> None:
        # Routed through _handle_command_at_head (not a raw controller call)
        # so a transient "database is locked" from unrelated concurrent
        # writers elsewhere in the DB — plausible even for a just-seeded run,
        # since SQLite's write lock is process/file-wide, not per-run — is
        # retried here instead of escaping run() uncaught and stranding the
        # run ACTIVE with no driver (see the graph_driver_crashed comment
        # below for the analogous risk in the main drive loop).
        run_state = await self._read_run_state(run_id)
        controller = GraphController(
            self._session_factory,
            self._clock,
            self._id_gen,
            journal_max_bytes=self._journal_max_bytes,
        )
        if run_state is None or run_state == "draft":
            await self._handle_command_at_head(controller, run_id, "accept_run")
            await self._handle_command_at_head(controller, run_id, "start")
        elif run_state == "queued":
            await self._handle_command_at_head(controller, run_id, "start")

    async def _resume_graph_lifecycle_after_recovery(self, run_id: str) -> None:
        """Resume a previously paused graph only after recovery reconciliation."""
        run_state = await self._read_run_state(run_id)
        if run_state not in {"paused", "resuming"}:
            return
        controller = GraphController(
            self._session_factory,
            self._clock,
            self._id_gen,
            journal_max_bytes=self._journal_max_bytes,
        )
        if run_state == "paused":
            await self._handle_command_at_head(controller, run_id, "resume")
        await self._handle_command_at_head(controller, run_id, "resume")

    async def _read_projection(self, run_id: str) -> GraphProjectionSnapshot:
        async with self._session_factory() as session:
            store = GraphEventStore(session)
            projection, _, _ = await store.load_projection_with_tail(run_id)
            facts = await store.read_bounded_runtime_projection_facts(run_id)
        return project_graph_projection_snapshot(facts or [], projection=projection)

    async def _read_run_state(self, run_id: str) -> str | None:
        """Read lifecycle state from the bounded runtime checkpoint.

        Bootstrap and operator reopen used to replay the whole authority log
        merely to inspect ``run_state``.  The checkpoint already owns that
        fact, so an oversized/missing checkpoint now surfaces the normal
        ``GraphReadModelUnavailable`` pause path instead.
        """
        async with self._session_factory() as session:
            projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
        return query_run_state(projection)

    async def _current_position(self, run_id: str) -> int:
        async with self._session_factory() as session:
            return await GraphEventStore(session).current_position(run_id)

    async def _get_run(self, run_id: str) -> Any:
        async with self._session_factory() as session:
            return await GraphRunLifecycleService(session).get_run(run_id)

    async def _ensure_finalization_receipt(self, run_id: str) -> None:
        await GraphRunFinalizer(self._session_factory).ensure_receipt(run_id)

    async def _apply_pause(
        self,
        run_id: str,
        reason: str,
        error_detail: str | None = None,
    ) -> None:
        async with self._session_factory() as session:
            service = GraphRunLifecycleService(session)
            view = await service.lifecycle_view(run_id)
            if "pause" in view.available_actions:
                await service.pause_run(run_id, reason=reason, error_detail=error_detail)

    async def _record_writer_quiescence_failure(self, run_id: str, detail: str) -> None:
        """Leave failed restart fencing visible as a durable stop intent."""
        async with self._session_factory() as session:
            service = GraphRunLifecycleService(session)
            view = await service.lifecycle_view(run_id)
            if "pause" in view.available_actions:
                await service.pause_run(
                    run_id,
                    reason="graph_writer_not_quiescent",
                    error_detail=detail,
                )

    async def _has_pending_clarification_lifecycle(self, run_id: str) -> bool:
        async with self._session_factory() as session:
            return await GraphRunLifecycleService(session).has_pending_clarification_lifecycle(
                run_id
            )


async def _renew_running_leases_near_expiry(
    run_id: str,
    controller: GraphLoopController,
    executor: GraphLoopExecutor,
    projection: GraphProjectionSnapshot,
    now: datetime,
) -> bool:
    renewal_deadline = now + timedelta(seconds=MANAGED_LEASE_RENEWAL_LEAD_SECONDS)
    renewed = False
    for lease in projection.active_leases.values():
        if not _active_lease_due_for_renewal(lease, renewal_deadline):
            continue
        execution_id = lease.get("execution_id")
        if not isinstance(execution_id, str) or not executor.is_running(execution_id):
            continue
        can_heartbeat = getattr(executor, "can_heartbeat", None)
        if not callable(can_heartbeat) or not can_heartbeat(execution_id):
            continue
        lease_id = lease.get("lease_id")
        node_id = lease.get("node_id")
        if not isinstance(lease_id, str) or not isinstance(node_id, str):
            continue
        payload: dict[str, object] = {
            "lease_id": lease_id,
            "node_id": node_id,
            "ttl_seconds": MANAGED_LEASE_TTL_SECONDS,
        }
        generation = lease.get("generation")
        if isinstance(generation, int) and not isinstance(generation, bool):
            payload["generation"] = generation
        delay_seconds = 0.01
        for attempt in range(5):
            try:
                result = await controller.handle_command(
                    run_id,
                    (position := await controller.current_position(run_id)),
                    "record_heartbeat",
                    payload,
                    context=GraphCommandContext(
                        run_id=run_id,
                        current_graph_position=position,
                    ),
                )
            except (OperationalError, StaleProjectionError) as exc:
                if not isinstance(
                    exc, StaleProjectionError
                ) and not is_retriable_sqlite_write_conflict(exc):
                    raise
                if attempt == 4:
                    raise
                await asyncio.sleep(delay_seconds)
                delay_seconds *= 2
                continue
            renewed = renewed or any(event.event_type == "lease_renewed" for event in result.events)
            break
    return renewed


async def _recover_orphaned_active_leases(
    run_id: str,
    controller: GraphLoopController,
    executor: GraphLoopExecutor,
    projection: GraphProjectionSnapshot,
    recovered_lease_ids: set[str],
    concluded_node_ids: set[str],
    *,
    orphan_states: frozenset[str] = frozenset({"running"}),
) -> bool:
    """Revoke active leases whose dispatched execution is no longer live on
    THIS executor, so the kernel reschedules (or, once retries are exhausted,
    fails) the node instead of the run staying wedged on a dead lease.

    Mirrors ``graph_runtime.dispatch.reconcile_runtime``'s startup recovery
    (leases with a gone execution become ``agent_died``) for the analogous
    mid-run case: a dispatched execution can finish without an accepted
    callback or an explicit agent_died — e.g. its submit was rejected — and
    the driver's own executor is the only thing that can say the execution
    is no longer live, since a single executor instance spans recovery and
    the drive loop.

    Three bounds keep this from spinning the drive loop forever:

    1. Each lease_id is attempted at most once per drive call
       (``recovered_lease_ids``, owned by the caller and shared across
       iterations): a lease the kernel refuses to revoke (command_rejected —
       e.g. a race already resolved it) is never retried.
    2. Passing ``max_attempts`` (the node's compiled retry budget, when the
       node has one) lets the kernel's own agent_died-retry budget in
       ``agent_died`` command handler fail the node terminally — same as the runtime's
       normal death path in ``graph_runtime.dispatch._agent_died``. This is
       the primary bound for compiled nodes.
    3. The graph projection's durable ``runtime_orphan_recovery_count`` caps
       orphan retries at ``MAX_NODE_RECOVERIES_PER_NODE`` across process
       restarts. Clarification resumes have a separate canonical retry policy
       and do not consume this budget. Required
       because bound 2 is opportunistic — dynamically-created nodes (planner
       patch ops) carry no max_attempts, so the kernel's v1 policy requeues
       them with a FRESH lease_id every time, defeating bound 1. Once a node
       exhausts this budget the driver issues
       a terminal ``agent_died(recovery_exhausted=True)`` command instead of another
       recovery attempt: the kernel revokes the lease and fails the node, so
       the run still pauses graph_blocked for an operator, but with the
       lease conclusively resolved rather than left ``active`` with nothing
       recorded. ``concluded_node_ids`` (owned by the caller, shared across
       iterations) then prevents a fresh lease_id handed to that same node
       from being recovered or concluded again during this drive call.
    """
    recovered = False
    for lease in projection.active_leases.values():
        lease_id = lease.get("lease_id")
        if not isinstance(lease_id, str) or lease_id in recovered_lease_ids:
            continue
        node_id = lease.get("node_id")
        node_state = projection.node_states.get(node_id) if isinstance(node_id, str) else None
        if node_state not in orphan_states:
            # This runs only after dispatch_pending() has returned and after
            # any durable retry backoff has been checked.  At that boundary a
            # leased node may be treated as orphaned by the immediate caller:
            # its consume-once outbox item may have been delivered by a
            # previous driver instance before a pause/restart.  Running nodes
            # remain under the stable-head guard because a completed runner
            # can legitimately await snapshot-publish finalization.
            continue
        execution_id = lease.get("execution_id")
        if isinstance(execution_id, str) and execution_id and executor.is_running(execution_id):
            # Still genuinely running on this executor — not orphaned.
            continue

        recovery_exhausted = False
        if isinstance(node_id, str):
            if node_id in concluded_node_ids:
                # Already conclusively revoked for this node during this drive
                # call; a fresh lease_id for it is the kernel's business now.
                continue
            if not runtime_retry_is_allowed(
                projection.runtime_orphan_recovery_counts.get(node_id, 0),
                MAX_NODE_RECOVERIES_PER_NODE,
            ):
                recovery_exhausted = True
        recovered_lease_ids.add(lease_id)
        payload: dict[str, object] = {
            "lease_id": lease_id,
            "reason": "runtime_execution_missing_no_callback",
        }
        max_attempts = (
            projection.node_max_attempts.get(node_id) if isinstance(node_id, str) else None
        )
        if isinstance(max_attempts, int):
            payload["max_attempts"] = max_attempts
        if isinstance(execution_id, str) and execution_id:
            payload["execution_id"] = execution_id
        if recovery_exhausted:
            payload["recovery_exhausted"] = True
            logger.warning(
                "GraphRunDriver: node %s on %s exhausted its orphan-recovery "
                "budget (%d); terminally revoking lease %s",
                node_id,
                run_id,
                MAX_NODE_RECOVERIES_PER_NODE,
                lease_id,
            )
        result = None
        delay_seconds = 0.01
        for attempt in range(3):
            try:
                result = await controller.handle_command(
                    run_id,
                    (position := await controller.current_position(run_id)),
                    "agent_died",
                    payload,
                    context=GraphCommandContext(
                        run_id=run_id,
                        current_graph_position=position,
                    ),
                )
            except StaleProjectionError:
                # The append was rejected and nothing landed, so re-issuing is
                # safe; if another actor resolved the lease meanwhile, the
                # re-issue is rejected ("unknown lease" / "lease not active"),
                # which is also fine.
                result = None
                if attempt == 2:
                    break
                await asyncio.sleep(delay_seconds)
                delay_seconds *= 2
                continue
            break
        if result is None:
            continue
        if any(event.event_type == "agent_died" for event in result.events):
            recovered = True
            if recovery_exhausted and isinstance(node_id, str):
                concluded_node_ids.add(node_id)
    return recovered


def _active_lease_due_for_renewal(lease: dict[str, Any], renewal_deadline: datetime) -> bool:
    expires_at = lease.get("expires_at")
    if not isinstance(expires_at, str):
        return False
    try:
        expires_at_dt = datetime.fromisoformat(expires_at)
    except ValueError:
        return False
    if expires_at_dt.tzinfo is None:
        expires_at_dt = expires_at_dt.replace(tzinfo=UTC)
    return expires_at_dt <= renewal_deadline


def _align_datetime_timezone(value: datetime, reference: datetime) -> datetime:
    if value.tzinfo is None and reference.tzinfo is not None:
        return value.replace(tzinfo=reference.tzinfo)
    if value.tzinfo is not None and reference.tzinfo is None:
        return value.replace(tzinfo=None)
    return value
