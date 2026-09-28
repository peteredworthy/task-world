"""Dependency injection for FastAPI endpoints."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Annotated, Any, TYPE_CHECKING, cast

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.api.auth import AuthConfig
from orchestrator.api.websocket import ConnectionManager
from orchestrator.artifacts import ArtifactStoreResolver, ProjectArtifactGarbageCollector
from orchestrator.config.enums import RoutineSource
from orchestrator.config.global_config import GlobalConfig
from orchestrator.db import (
    RunRepository,
    RunLifecycleProjector,
    SqliteEventStore,
    create_wired_event_store_v2,
)
from orchestrator.workflow import LocalAutoVerifyRunner
from orchestrator.workflow import PersistentEventEmitter
from orchestrator.workflow import (
    EventSignalTransport,
    SignalTransport,
    WorkflowEvent,
)
from orchestrator.workflow.service import WorkflowService
from orchestrator.graph_runtime import GraphRunLifecycleService
from orchestrator.envfiles.store import EnvFileStore
from orchestrator.envfiles.lifecycle import EnvFileLifecycle
from orchestrator.git import TestRunner
from orchestrator.runners import AgentRunnerExecutor, fetch_codex_models
from orchestrator.runners.agent_detector import ToolDetector

if TYPE_CHECKING:
    from orchestrator.graph_runtime import (
        ReliablePlanQualificationRun,
        CrashBarrier,
        GraphDispatchContext,
        RunnerOwnedProcessRegistry,
    )
    from orchestrator.graph_runtime.graph_mcp_registry import GraphMcpExecutionRegistry
    from orchestrator.graph_runtime.store import GraphEventStore


def get_crash_barrier_status_reader() -> "CrashBarrier":
    """Build a stateless reader over the process-external crash-barrier files."""
    from orchestrator.graph_runtime import crash_barrier_from_environment

    return crash_barrier_from_environment(
        os.environ,
        state_dir=Path.cwd() / ".orchestrator" / "state" / "crash-barriers",
    )


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    """Get the session factory from app state."""
    return request.app.state.session_factory  # type: ignore[no-any-return]


def get_connection_manager(request: Request) -> ConnectionManager:
    """Get the WebSocket connection manager from app state."""
    return request.app.state.connection_manager  # type: ignore[no-any-return]


def get_artifact_store_resolver(request: Request) -> ArtifactStoreResolver:
    """Get the run-scoped artifact store resolver owned by the composition root."""
    return request.app.state.artifact_store_resolver  # type: ignore[no-any-return]


def get_artifact_garbage_collector(request: Request) -> ProjectArtifactGarbageCollector:
    """Get the composition-root-owned project-scoped GC coordinator."""
    return request.app.state.artifact_gc  # type: ignore[no-any-return]


async def get_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """Yield a database session from the app's session factory."""
    session_factory = request.app.state.session_factory
    async with session_factory() as session:
        yield session


async def get_signal_transport(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SignalTransport:
    """Return the signal transport for the current request.

    If a transport override is stored in ``app.state.signal_transport`` (e.g.
    an ``InMemorySignalTransport`` injected by tests), that instance is
    returned directly.  Otherwise an ``EventSignalTransport`` backed by the
    events_v2 table is returned.
    """
    override: SignalTransport | None = getattr(request.app.state, "signal_transport", None)
    if override is not None:
        return override
    store = create_wired_event_store_v2(
        session,
        journal_max_bytes=request.app.state.global_config.journal.max_bytes,
    )
    projector = RunLifecycleProjector()
    return EventSignalTransport(store, projector)


async def get_graph_run_lifecycle_service(
    session: Annotated[AsyncSession, Depends(get_session)],
    signal_transport: Annotated[SignalTransport, Depends(get_signal_transport)],
) -> GraphRunLifecycleService:
    return GraphRunLifecycleService(session, signal_transport)


async def get_run_repository(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RunRepository:
    return RunRepository(session)


async def get_event_store_v2(
    session: Annotated[AsyncSession, Depends(get_session)],
    request: Request = cast(Request, None),
) -> SqliteEventStore:
    max_bytes = 64 * 1024 * 1024
    app = getattr(request, "app", None)
    if app is not None:
        max_bytes = app.state.global_config.journal.max_bytes
    return create_wired_event_store_v2(
        session,
        journal_max_bytes=max_bytes,
    )


async def get_graph_store(
    session: Annotated[AsyncSession, Depends(get_session)],
    request: Request = cast(Request, None),
) -> GraphEventStore:
    from orchestrator.graph_runtime.store import GraphEventStore

    max_bytes = 64 * 1024 * 1024
    app = getattr(request, "app", None)
    if app is not None:
        max_bytes = app.state.global_config.journal.max_bytes
    return GraphEventStore(session, journal_max_bytes=max_bytes)


def get_env_lifecycle(request: Request) -> EnvFileLifecycle | None:
    """Get the env file lifecycle from app state, if configured."""
    return getattr(request.app.state, "env_lifecycle", None)


def get_global_config(request: Request) -> GlobalConfig:
    """Get global configuration from app state."""
    return request.app.state.global_config  # type: ignore[no-any-return]


def get_lock_manager(request: Request) -> Any:
    """Get the shared lock manager from app state."""
    return request.app.state.lock_manager


async def get_workflow_service(
    session: Annotated[AsyncSession, Depends(get_session)],
    repo: Annotated[RunRepository, Depends(get_run_repository)],
    store_v2: Annotated[SqliteEventStore, Depends(get_event_store_v2)],
    env_lifecycle: Annotated[EnvFileLifecycle | None, Depends(get_env_lifecycle)],
    global_config: Annotated[GlobalConfig, Depends(get_global_config)],
    signal_transport: Annotated[SignalTransport, Depends(get_signal_transport)],
    connection_manager: Annotated[ConnectionManager, Depends(get_connection_manager)],
    lock_manager: Annotated[Any, Depends(get_lock_manager)],
    artifact_gc: Annotated[
        ProjectArtifactGarbageCollector, Depends(get_artifact_garbage_collector)
    ],
) -> WorkflowService:
    emitter = PersistentEventEmitter(store_v2)

    # Wire events to WebSocket broadcast
    manager = connection_manager

    def _on_event(event: WorkflowEvent) -> None:
        """Schedule async WebSocket broadcast from sync listener callback."""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(manager.broadcast_event(event))
        except RuntimeError:
            pass  # asyncio.get_running_loop() raises when no loop is running (e.g. tests)

    emitter.add_listener(_on_event)

    return WorkflowService(
        session=session,
        repo=repo,
        event_emitter=emitter,
        auto_verify_runner=LocalAutoVerifyRunner(),
        lock_manager=lock_manager,
        global_config=global_config,
        env_lifecycle=env_lifecycle,
        signal_transport=signal_transport,
        event_store_v2=store_v2,
        artifact_gc=artifact_gc,
    )


async def get_event_emitter(
    store_v2: Annotated[SqliteEventStore, Depends(get_event_store_v2)],
    connection_manager: Annotated[ConnectionManager, Depends(get_connection_manager)],
) -> PersistentEventEmitter:
    """Create a PersistentEventEmitter wired to WebSocket broadcast."""
    emitter = PersistentEventEmitter(store_v2)
    manager = connection_manager

    def _on_event(event: WorkflowEvent) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(manager.broadcast_event(event))
        except RuntimeError:
            pass

    emitter.add_listener(_on_event)
    return emitter


def get_routine_dirs(request: Request) -> list[tuple[Path, RoutineSource]]:
    """Get routine directories from app state."""
    return request.app.state.routine_dirs  # type: ignore[no-any-return]


def get_auth_config(request: Request) -> AuthConfig:
    """Get auth configuration from app state."""
    return request.app.state.auth_config  # type: ignore[no-any-return]


def get_repos_path(request: Request) -> Path:
    """Get the repos directory path from global config."""
    config: GlobalConfig = request.app.state.global_config
    return config.paths.get_repos_path()


def get_worktrees_path(request: Request) -> Path:
    """Get the worktrees directory path from global config."""
    config: GlobalConfig = request.app.state.global_config
    return config.paths.get_worktrees_path()


def get_runner_executor(request: Request) -> AgentRunnerExecutor:
    """Get the agent executor from app state."""
    return request.app.state.runner_executor  # type: ignore[no-any-return]


def get_envfile_store(request: Request) -> EnvFileStore:
    """Get the env file store from app state."""
    return request.app.state.envfile_store  # type: ignore[no-any-return]


def get_test_runner(request: Request) -> TestRunner:
    """Get the TestRunner singleton from app state."""
    return request.app.state.test_runner  # type: ignore[no-any-return]


def get_tool_detector(request: Request) -> ToolDetector:
    """Get the ToolDetector singleton from app state."""
    return request.app.state.tool_detector  # type: ignore[no-any-return]


def get_summary_caches(request: Request) -> dict[str, Any]:
    """Get the run-scoped SummaryCache dict from app state."""
    return request.app.state.summary_caches  # type: ignore[no-any-return]


def get_git_cloner(request: Request) -> "Callable[[str, Path], Awaitable[None]]":
    """Return the git-clone callable.

    In production this runs ``git clone`` as a subprocess.  Tests override it
    by setting ``app.state.git_cloner`` to a no-op or error-raising stub,
    removing any real I/O from the test suite.
    """
    return getattr(request.app.state, "git_cloner", _default_git_clone)  # type: ignore[no-any-return]


async def _default_git_clone(url: str, dest: Path) -> None:
    """Clone *url* into *dest* using a subprocess git clone."""
    import asyncio as _asyncio
    from fastapi import HTTPException as _HTTPException

    proc = await _asyncio.create_subprocess_exec(
        "git",
        "clone",
        url,
        str(dest),
        stdout=_asyncio.subprocess.PIPE,
        stderr=_asyncio.subprocess.PIPE,
    )
    try:
        _, stderr_bytes = await _asyncio.wait_for(proc.communicate(), timeout=60.0)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise _HTTPException(status_code=422, detail="Failed to clone: timed out")
    if proc.returncode != 0:
        stderr = stderr_bytes.decode(errors="replace").strip()
        raise _HTTPException(status_code=422, detail=f"Failed to clone: {stderr}")


def get_codex_models_fn(request: Request) -> "Callable[[], list[str]]":
    """Return the callable used to fetch available Codex model IDs.

    In production this spawns a short-lived ``codex app-server`` subprocess
    via ``fetch_codex_models()``.  Tests override by setting
    ``app.state.codex_models_fn`` to a custom callable, e.g.
    ``lambda: ["gpt-5.3-codex"]``.
    """
    return getattr(request.app.state, "codex_models_fn", fetch_codex_models)  # type: ignore[no-any-return]


ReliablePlanQualifier = Callable[..., Awaitable["ReliablePlanQualificationRun"]]


def get_reliable_plan_qualifier(request: Request) -> ReliablePlanQualifier:
    """Return the callable that runs canonical reliable-plan qualification.

    It is called as ``qualifier(manifest, root=path)``. Production runs the
    deterministic scenarios; tests may set ``app.state.reliable_plan_qualifier``
    to reuse a joined run they already executed.
    """
    from orchestrator.graph_runtime import run_reliable_plan_product_path_scenarios

    return getattr(  # type: ignore[no-any-return]
        request.app.state,
        "reliable_plan_qualifier",
        run_reliable_plan_product_path_scenarios,
    )


def get_current_user() -> str:
    """Get current user for human interaction actions.

    For now, returns a default user. Will be wired to auth system later.
    """
    return "default-user"


def make_service_factory(
    *,
    connection_manager: ConnectionManager | None = None,
    lock_manager: Any | None = None,
    signal_transport_override: SignalTransport | None = None,
    global_config: GlobalConfig | None = None,
    env_lifecycle: EnvFileLifecycle | None = None,
    artifact_gc: ProjectArtifactGarbageCollector | None = None,
) -> Callable[[AsyncSession], Awaitable[WorkflowService]]:
    """Return a WorkflowService factory for background tasks.

    Unlike ``get_workflow_service`` (request-scoped via ``Depends``), this
    factory is for components that manage their own sessions: the signal
    consumer, stale-run sweeper, startup recovery, and MCP tool handler.

    The returned callable is ``async (session) -> WorkflowService`` and can
    be passed directly to ``SignalConsumer(create_service=...)``.

    Parameters
    ----------
    connection_manager:
        When provided, emitted events are broadcast to WebSocket clients.
    lock_manager:
        Shared pessimistic lock manager, or ``None`` to disable locking.
    signal_transport_override:
        In-memory transport injected by tests.  When ``None`` an
        ``EventSignalTransport`` bound to the session is used instead.
    global_config:
        Application-wide configuration, forwarded to ``WorkflowService``.
    env_lifecycle:
        Env-file lifecycle manager, forwarded to ``WorkflowService``.
    """

    async def _create(session: AsyncSession) -> WorkflowService:
        repo = RunRepository(session)
        store_v2 = create_wired_event_store_v2(session)
        emitter = PersistentEventEmitter(store_v2)

        if connection_manager is not None:
            manager = connection_manager  # narrow type for pyright (closures don't re-check guard)

            def _on_event(event: WorkflowEvent) -> None:
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(manager.broadcast_event(event))
                except RuntimeError:
                    pass

            emitter.add_listener(_on_event)

        transport: SignalTransport = signal_transport_override or EventSignalTransport(
            store_v2, RunLifecycleProjector()
        )

        return WorkflowService(
            session=session,
            repo=repo,
            event_emitter=emitter,
            auto_verify_runner=LocalAutoVerifyRunner(),
            lock_manager=lock_manager,
            signal_transport=transport,
            global_config=global_config,
            env_lifecycle=env_lifecycle,
            event_store_v2=store_v2,
            artifact_gc=artifact_gc,
        )

    return _create


def make_workflow_runner(
    executor: AgentRunnerExecutor | None,
) -> Callable[[Any], Awaitable[None]]:
    """Return a workflow runner callback for ``SignalConsumer``.

    Called by the consumer after ``RUN_START`` / ``RESUME`` to set up a
    worktree (if needed) and spawn the agent executor loop.
    """

    async def _run(workflow: Any) -> None:
        if executor is not None:
            await executor.setup_and_spawn(workflow.run_id)

    return _run


def make_workflow_preparer(
    executor: AgentRunnerExecutor | None,
) -> Callable[[str, dict[str, Any] | None], Awaitable[bool]]:
    """Return a callback that prepares run resources before activation."""

    async def _prepare(run_id: str, payload: dict[str, Any] | None = None) -> bool:
        if executor is None:
            return True
        reset_worktree = bool(payload and payload.get("resume_strategy") == "reset_worktree")
        return await executor.prepare_worktree(run_id, reset_worktree=reset_worktree)

    return _prepare


class GraphRunnerCallbacks:
    """Injected graph driver plus its ownership-safe lifecycle drain boundary."""

    def __init__(
        self,
        run: Callable[[str], Awaitable[None]],
        quiesce_run: Callable[[str, str, bool], Awaitable[None]],
    ) -> None:
        self._run = run
        self._quiesce_run = quiesce_run

    async def __call__(self, run_id: str) -> None:
        await self._run(run_id)

    async def quiesce_run(
        self,
        run_id: str,
        reason: str,
        retry_after_recovery: bool,
    ) -> None:
        await self._quiesce_run(run_id, reason, retry_after_recovery)


def make_graph_runner(
    session_factory: async_sessionmaker[AsyncSession],
    service_factory: Callable[[AsyncSession], Awaitable[WorkflowService]],
    connection_manager: ConnectionManager | None = None,
    artifact_stores: ArtifactStoreResolver | None = None,
    journal_max_bytes: int = 64 * 1024 * 1024,
    graph_mcp_registry: "GraphMcpExecutionRegistry | None" = None,
    base_url: str | None = None,
    process_registry: "RunnerOwnedProcessRegistry | None" = None,
    crash_barrier: "CrashBarrier | None" = None,
) -> GraphRunnerCallbacks:
    """Return a graph run driver callback for ``SignalConsumer``.

    ``graph_mcp_registry`` is accepted here so callers (``api/app.py``) can
    supply the process-wide registry, and is forwarded into
    ``build_graph_runtime`` below so ``GraphDispatchExecutor`` can mount a
    per-execution graph MCP tool server around each graph-capable node.

    ``base_url`` is the orchestrator's own externally-reachable base URL
    (e.g. ``http://localhost:{port}``), used to build the per-execution
    graph MCP SSE URL handed to subprocess agents. Callers should derive
    this from the running server's configured port rather than relying on
    the ``http://localhost:8000`` fallback, since worktree/dev instances
    commonly listen on other ports.
    """
    from orchestrator.graph_runtime import (
        RunnerOwnedProcessRegistry,
        crash_barrier_from_environment,
    )
    from orchestrator.runners import OutputBatcher

    output_batcher = OutputBatcher(
        session_factory=session_factory,
        connection_manager=connection_manager,
    )
    process_registry = process_registry or RunnerOwnedProcessRegistry()
    crash_barrier = crash_barrier or crash_barrier_from_environment(
        os.environ, reconcile_process_loss=True
    )

    async def on_agent_output(context: "GraphDispatchContext", lines: list[str]) -> None:
        task_id = str(
            context.node_payload.get("task_id")
            or context.node_payload.get("task_region_id")
            or context.node_id
        )
        attempt_num = int(context.node_payload.get("attempt_number") or 1)
        for line in lines:
            await output_batcher.add_line(
                context.run_id, task_id, attempt_num, line, node_id=context.node_id
            )

    driver: Any | None = None

    def _driver() -> Any:
        from orchestrator.graph_runtime import build_graph_runtime
        from orchestrator.workflow.graph_driver import GraphRunDriver

        nonlocal driver
        if driver is None:
            driver = GraphRunDriver(
                session_factory,
                service_factory,
                on_agent_output=on_agent_output,
                artifact_stores=artifact_stores,
                process_registry=process_registry,
                journal_max_bytes=journal_max_bytes,
                runtime_builder=partial(
                    build_graph_runtime,
                    journal_max_bytes=journal_max_bytes,
                    graph_mcp_registry=graph_mcp_registry,
                    base_url=base_url or "http://localhost:8000",
                    crash_barrier=crash_barrier,
                ),
            )
        return driver

    async def _run(run_id: str) -> None:
        try:
            await _driver().run(run_id)
        finally:
            await output_batcher.flush_immediate()

    async def _quiesce_run(
        run_id: str,
        reason: str,
        retry_after_recovery: bool,
    ) -> None:
        await _driver().quiesce_run(run_id, reason, retry_after_recovery)
        await output_batcher.flush_immediate()

    return GraphRunnerCallbacks(_run, _quiesce_run)
