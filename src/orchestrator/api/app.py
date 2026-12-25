"""FastAPI application factory."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import copy
from functools import cache
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute, request_response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from orchestrator.api.auth import (
    AuthConfig,
    create_token,
    get_require_auth,
    get_require_ws_auth,
    resolve_auth_config,
)
from orchestrator.api.errors import register_error_handlers
from orchestrator.api.websocket import BatchingConnectionManager, ConnectionManager
from orchestrator.artifacts import (
    ArtifactRootResolver,
    ArtifactStoreResolver,
    FilesystemArtifactStore,
    ProjectArtifactGarbageCollector,
)
from orchestrator.config.enums import RoutineSource
from orchestrator.config.global_config import GlobalConfig, load_global_config
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph_runtime.graph_mcp_registry import GraphMcpExecutionRegistry
from orchestrator.state.models import Run
from orchestrator.envfiles.store import EnvFileStore
from orchestrator.envfiles.lifecycle import EnvFileLifecycle
from orchestrator.envfiles.cleanup import EnvFileCleanup
from orchestrator.git import resolve_main_worktree

logger = logging.getLogger(__name__)


_STARTUP_RECOVERY_RUN_STAGGER_SECONDS = 0.25


@cache
def _project_root(directory: Path) -> Path:
    """The main checkout that ``directory`` belongs to. Asks Git once per process."""
    root = resolve_main_worktree(directory)
    if root is None:
        raise ValueError("artifact_project_root is required outside a git worktree")
    return root


async def cleanup_startup_worktrees_once(
    app: FastAPI,
    *,
    before_expiry_recheck: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """Expire checkouts only after rechecking the owning lifecycle under a DB lock.

    A graph is eligible only after accepted-tree finalization. Failed and
    finalization-failed graphs remain resumable, so they are retained. Holding
    SQLite's writer lock through the final check and Git removal prevents a
    queued resume from reopening between the decision and deletion.
    """
    import asyncio
    import subprocess
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import func, select, text

    from orchestrator.db import EventV2Model, RunModel, RunRepository
    from orchestrator.git import WorktreeManager, WorktreeNotFoundError
    from orchestrator.graph_runtime import (
        has_unsettled_semantic_workspaces,
        read_graph_lifecycle_view,
    )

    session_factory = app.state.session_factory
    global_config = app.state.global_config
    # Lifespan invokes this before starting the consumer, recovery, or API.
    # Under the supported single-server deployment no new local owner can
    # start between this check and cleanup. Query failures must abort cleanup.
    if await has_unsettled_semantic_workspaces(session_factory):
        logger.warning("Deferring startup worktree cleanup: a semantic workspace is unresolved")
        return 0
    async with session_factory() as session:
        all_runs = await RunRepository(session).list_all()
    all_run_ids = {run.id for run in all_runs}
    retention = timedelta(days=global_config.paths.worktree_retention_days)
    cutoff = datetime.now(timezone.utc) - retention
    repos_dir = global_config.paths.get_repos_path()
    worktrees_dir = global_config.paths.get_worktrees_path()
    if not repos_dir.is_dir():
        return 0
    total_removed = 0
    for repo_dir in repos_dir.iterdir():
        if repo_dir.is_dir() and (repo_dir / ".git").exists():
            await asyncio.to_thread(
                subprocess.run,
                ["git", "worktree", "prune"],
                cwd=repo_dir,
                capture_output=True,
            )
            wt_mgr = WorktreeManager(
                repo_dir,
                worktrees_dir,
                server_port=global_config.server.port,
                worktree_base_port=global_config.server.worktree_base_port,
            )
            worktree_list = await asyncio.to_thread(wt_mgr.list)
            if not all_run_ids and any(
                wt.branch.startswith("orchestrator/run-") for wt in worktree_list
            ):
                logger.warning(
                    "Startup worktree cleanup found an empty run database; retaining checkouts"
                )
                return total_removed
            for worktree in worktree_list:
                if not worktree.branch.startswith("orchestrator/run-"):
                    continue
                run_id = worktree.branch.removeprefix("orchestrator/run-")
                if before_expiry_recheck is not None:
                    await before_expiry_recheck(run_id)
                async with session_factory() as session:
                    # The lock protects the final eligibility read and Git deletion
                    # from concurrent signal acceptance or graph finalization.
                    await session.execute(text("BEGIN IMMEDIATE"))
                    row = await session.get(RunModel, run_id)
                    expired = False
                    if row is not None:
                        view = await read_graph_lifecycle_view(session, run_id)
                        if view.status == "completed" and view.finalization_receipt:
                            receipt_time = await session.scalar(
                                select(EventV2Model.timestamp)
                                .where(
                                    EventV2Model.aggregate_id == run_id,
                                    EventV2Model.event_type == "run_worktree_commit_completed",
                                    func.json_extract(EventV2Model.payload, "$.commit_type")
                                    == "graph_run_finalization",
                                    func.json_extract(
                                        EventV2Model.payload, "$.accepted_tree_sha"
                                    ).is_not(None),
                                )
                                .order_by(EventV2Model.position.desc())
                                .limit(1)
                            )
                            if receipt_time is not None:
                                timestamp = datetime.fromisoformat(receipt_time)
                                expired = timestamp.astimezone(timezone.utc) < cutoff
                    if expired:
                        try:
                            await asyncio.to_thread(wt_mgr.delete_path, worktree.path, force=True)
                            total_removed += 1
                        except WorktreeNotFoundError:
                            pass
                    await session.commit()
    return total_removed


def _topological_sort_children_first(runs: list[Run]) -> list[Run]:
    """Order runs so each run appears after every descendant in the input set.

    Uses each run's `parent_run_id` link. Runs whose parent is not in the input
    set (typical: parent is ACTIVE, terminal, or unrelated) are treated as
    roots and emitted last among their tree level. Cycles cannot occur given
    the parent/child invariant but are tolerated defensively.
    """
    by_id = {r.id: r for r in runs}
    children_of: dict[str, list[str]] = {r.id: [] for r in runs}
    roots: list[str] = []
    for r in runs:
        pid = r.parent_run_id
        if pid in by_id:
            children_of[pid].append(r.id)
        else:
            roots.append(r.id)

    ordered: list[Run] = []
    visited: set[str] = set()

    def visit(run_id: str) -> None:
        if run_id in visited:
            return
        visited.add(run_id)
        for child_id in children_of.get(run_id, []):
            visit(child_id)
        ordered.append(by_id[run_id])

    for root_id in roots:
        visit(root_id)
    # Defensive: any cycle-bound nodes the root walk missed.
    for r in runs:
        visit(r.id)
    return ordered


async def run_graph_startup_recovery_once(app: FastAPI) -> None:
    """Re-arm graph-execution runs after a server restart / reload.

    Graph runs are driven by ``GraphRunDriver``. In-flight recovery —
    redispatching pending outbox rows and converting
    dead leases to ``agent_died`` — happens inside ``GraphRunDriver.run()`` when
    re-armed (single executor across recovery and the drive loop). This handler
    only selects the runs to re-arm.
    """
    import asyncio as _asyncio
    from orchestrator.db import RunRepository
    from orchestrator.graph_runtime import (
        GraphEventStore,
        GraphRunLifecycleService,
        read_graph_lifecycle_view,
    )

    session_factory = app.state.session_factory
    consumer = getattr(app.state, "signal_consumer", None)
    if consumer is None:
        return

    try:
        async with session_factory() as session:
            repo = RunRepository(session)
            runs = await repo.list_all(include_action_logs=False)
        to_rearm: list[Run] = []
        for run in runs:
            try:
                async with session_factory() as session:
                    store = GraphEventStore(session)
                    if await store.current_position(run.id) == 0:
                        continue
                    # Lifecycle classification consumes disposable compact views;
                    # rebuild them before deciding which historical runs are active.
                    await store.ensure_runtime_projection_checkpoint(run.id)
                    await store.ensure_read_models(run.id)
                    await session.commit()
                    lifecycle = await read_graph_lifecycle_view(session, run.id)
                    if lifecycle.status == "paused" and lifecycle.pause_kind == "system_shutdown":
                        # The signal consumer applies and revalidates this exact pause.
                        await GraphRunLifecycleService(session).enqueue_shutdown_resume(run.id)
                    elif lifecycle.status in {
                        "active",
                        "stopping",
                        "finalizing",
                        "finalization_failed",
                    }:
                        to_rearm.append(run)
            except _asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Graph startup recovery: could not inspect run %s", run.id)

        for run in _topological_sort_children_first(to_rearm):
            try:
                if await consumer.arm_graph_run(run.id):
                    logger.info("Graph startup recovery: re-armed graph run %s", run.id)
                    await _asyncio.sleep(_STARTUP_RECOVERY_RUN_STAGGER_SECONDS)
            except _asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Graph startup recovery: could not re-arm run %s", run.id)
    except _asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Graph startup recovery failed")


class GraphArchivalMaintenanceCursor(BaseModel):
    """Caller-owned round-robin position for bounded archival maintenance."""

    after_run_id: str | None = None


async def advance_graph_archival_maintenance_once(
    app: FastAPI, *, cursor: GraphArchivalMaintenanceCursor | None = None
) -> bool:
    """Rebuild one dirty run's complete archival generation."""
    from sqlalchemy import select

    from orchestrator.db import GraphArchivalViewCheckpointModel, RunModel
    from orchestrator.graph_runtime import GraphEventStore, GraphReadModelUnavailable

    session_factory = app.state.session_factory
    async with session_factory() as session:
        query = (
            select(GraphArchivalViewCheckpointModel.run_id)
            .join(RunModel, RunModel.id == GraphArchivalViewCheckpointModel.run_id)
            .where(GraphArchivalViewCheckpointModel.target_position.is_not(None))
            .order_by(GraphArchivalViewCheckpointModel.run_id)
            .limit(1)
        )
        run_id = await session.scalar(
            query.where(GraphArchivalViewCheckpointModel.run_id > cursor.after_run_id)
            if cursor is not None and cursor.after_run_id is not None
            else query
        )
        if run_id is None and cursor is not None and cursor.after_run_id is not None:
            run_id = await session.scalar(query)
        if run_id is None:
            return False
        if cursor is not None:
            # Advance before rebuilding: rollback or a rejected history must not
            # pin the worker to this run and starve later dirty generations.
            cursor.after_run_id = str(run_id)
        store = GraphEventStore(session)
        try:
            await store.rebuild_archival_views(str(run_id))
        except GraphReadModelUnavailable as exc:
            logger.warning("Graph archival maintenance deferred %s: %s", run_id, exc)
            await session.commit()
            return False
        await session.commit()
    return True


async def run_graph_archival_maintenance(app: FastAPI) -> None:
    """Continuously publish dirty archival generations outside public GETs."""
    import asyncio as _asyncio

    cursor = GraphArchivalMaintenanceCursor()
    while True:
        try:
            if not await advance_graph_archival_maintenance_once(app, cursor=cursor):
                await _asyncio.sleep(0.25)
                continue
            # Give command/outbox traffic a scheduling point between runs.
            await _asyncio.sleep(0)
        except _asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Graph archival maintenance slice failed: %s", exc)
            await _asyncio.sleep(0.25)


@asynccontextmanager
async def _lifespan_core(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan: create tables on startup, stop background work on shutdown."""
    from orchestrator.db import RunRepository
    from orchestrator.api.deps import (
        make_graph_lifecycle_service_factory,
        make_service_factory,
    )

    await init_db(app.state.engine)

    session_factory = app.state.session_factory
    if app.state.maintenance_mode:
        from orchestrator.db import (
            ProjectionRegistry,
            bootstrap_from_jsonl,
            resolve_default_journal_path,
        )

        # Validate recovery inputs without importing history or starting execution.
        journal_path = resolve_default_journal_path(app.state.engine.url.database)
        async with session_factory() as session:
            await bootstrap_from_jsonl(
                session, journal_path, ProjectionRegistry(), validate_only=True
            )
        yield
        return

    # Validate current graph-only journals on every startup. Import and rebuild
    # metadata only when SQL events are empty; populated SQL remains authority.
    # In-memory stores normally have no configured journal.
    from orchestrator.db import bootstrap_from_jsonl
    from orchestrator.db import (
        ProjectionRegistry,
        RunStateProjector,
        resolve_default_journal_path,
        drain_committed_events_to_journal,
    )

    _journal_path = resolve_default_journal_path(getattr(app.state.engine.url, "database", None))
    async with session_factory() as _boot_session:
        _boot_registry = ProjectionRegistry()
        _boot_registry.register(RunStateProjector())
        await bootstrap_from_jsonl(_boot_session, _journal_path, _boot_registry)
        if _journal_path is not None:
            await drain_committed_events_to_journal(
                _boot_session,
                _journal_path,
                max_bytes=app.state.global_config.journal.max_bytes,
                use_checkpoint=True,
            )
        await _boot_session.commit()

    # Build and store the shared WorkflowService factory for background tasks
    # (signal consumer, stale-run sweeper, startup recovery, MCP handler).
    # Request handlers continue to use get_workflow_service() via Depends().
    service_factory = make_service_factory(
        connection_manager=app.state.connection_manager,
        lock_manager=getattr(app.state, "lock_manager", None),
        signal_transport_override=getattr(app.state, "signal_transport", None),
        global_config=app.state.global_config,
        env_lifecycle=getattr(app.state, "env_lifecycle", None),
        artifact_gc=app.state.artifact_gc,
    )
    app.state.service_factory = service_factory
    from orchestrator.graph_runtime import GraphWorktreePreparer

    app.state.graph_worktree_preparer = GraphWorktreePreparer(
        session_factory,
        service_factory,
        app.state.global_config,
        allow_missing_repository=app.state.graph_worktree_allow_missing_repository,
    )

    # Seed factory-default agents (Planner, Builder, Verifier) if not present
    from orchestrator.runners import seed_default_agents

    async with session_factory() as _seed_session:
        await seed_default_agents(_seed_session)
    # Clean up orphaned env file snapshots
    if hasattr(app.state, "envfile_store"):
        try:
            async with session_factory() as session:
                repo = RunRepository(session)
                cleanup = EnvFileCleanup(app.state.envfile_store)
                active_ids: set[str] = {run.id for run in await repo.list_all()}
                removed = cleanup.cleanup_deleted_runs(active_ids)
                if removed:
                    logger.info(f"Cleaned up {removed} orphaned env file snapshot(s)")
        except Exception as e:
            logger.warning(f"Env file cleanup failed: {e}")

    # Clean up expired worktrees
    try:
        total_removed = await cleanup_startup_worktrees_once(app)
        if total_removed:
            logger.info(f"Cleaned up {total_removed} expired/orphaned worktree(s)")
    except Exception as e:
        logger.warning(f"Worktree cleanup failed: {e}")

    # Start signal consumer — must start before any signals can be enqueued (R3).
    from orchestrator.api.deps import make_graph_runner
    from orchestrator.graph_runtime import (
        GraphConflictResolutionJobs,
        RunnerOwnedProcessRegistry,
    )
    from orchestrator.workflow import SignalConsumer

    graph_process_registry = RunnerOwnedProcessRegistry()
    graph_conflict_jobs = GraphConflictResolutionJobs(
        session_factory, process_registry=graph_process_registry
    )
    await graph_conflict_jobs.start()
    graph_runner = make_graph_runner(
        session_factory,
        service_factory,
        connection_manager=app.state.connection_manager,
        artifact_stores=app.state.artifact_store_resolver,
        journal_max_bytes=app.state.global_config.journal.max_bytes,
        graph_mcp_registry=app.state.graph_mcp_registry,
        base_url=f"http://localhost:{app.state.global_config.server.port}",
        process_registry=graph_process_registry,
        crash_barrier=getattr(app.state, "graph_crash_barrier", None),
    )
    signal_consumer = SignalConsumer(
        session_factory=session_factory,
        create_service=service_factory,
        create_graph_lifecycle_service=make_graph_lifecycle_service_factory(
            connection_manager=app.state.connection_manager
        ),
        graph_runner=graph_runner,
        graph_execution_quiescence_preparer=graph_process_registry.prepare_run_quiescence,
        graph_execution_quiescer=graph_process_registry.quiesce_run,
        graph_safe_effect_drainer=graph_runner.quiesce_run,
        graph_semantic_workspace_reconciler=graph_runner.reconcile_semantic_workspaces,
        graph_owner_checker=graph_process_registry.has_run_owners,
        workflow_preparer=app.state.graph_worktree_preparer.prepare,
        journal_max_bytes=app.state.global_config.journal.max_bytes,
    )
    app.state.signal_consumer = signal_consumer
    await signal_consumer.start()

    # Register quota-capable agent instances for the tool detector.
    # Test fixtures skip lifespan, so quota stays None.
    try:
        from orchestrator.runners import (  # noqa: PLC0415
            ClaudeCliQuotaAgent,
            CodexServerAgent,
            OpenHandsQuotaAgent,
        )

        tool_detector = getattr(app.state, "tool_detector", None)
        if tool_detector is not None:
            for _agent in [
                OpenHandsQuotaAgent(),
                CodexServerAgent(),
                ClaudeCliQuotaAgent(),
            ]:
                tool_detector.register_quota_agent(_agent)
    except Exception:
        pass  # Quota fetching is non-critical

    import asyncio as _asyncio

    graph_recovery_task = _asyncio.create_task(run_graph_startup_recovery_once(app))
    app.state.graph_recovery_task = graph_recovery_task

    graph_archival_maintenance_task = _asyncio.create_task(run_graph_archival_maintenance(app))
    app.state.graph_archival_maintenance_task = graph_archival_maintenance_task

    yield

    if not graph_recovery_task.done():
        graph_recovery_task.cancel()
        try:
            await graph_recovery_task
        except _asyncio.CancelledError:
            pass

    if not graph_archival_maintenance_task.done():
        graph_archival_maintenance_task.cancel()
        try:
            await graph_archival_maintenance_task
        except _asyncio.CancelledError:
            pass

    await graph_conflict_jobs.stop()

    # Stop signal consumer
    await signal_consumer.stop()


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Log the boundaries of the core lifespan, then close the database."""
    session_dir = os.environ.get("ORCHESTRATOR_SERVER_SESSION_DIR")
    session_id = Path(session_dir).name if session_dir else None
    logger.info("Server lifespan starting pid=%s session=%s", os.getpid(), session_id)
    try:
        try:
            async with _lifespan_core(app):
                logger.info("Server lifespan ready pid=%s session=%s", os.getpid(), session_id)
                try:
                    yield
                finally:
                    logger.info(
                        "Server lifespan stopping pid=%s session=%s", os.getpid(), session_id
                    )
        finally:
            # Also after a refused startup: idle connections would leave WAL files
            # behind, and a restore refuses a path that has them.
            await app.state.engine.dispose()
    except BaseException:
        logger.exception(
            "Server lifespan terminated with an error pid=%s session=%s", os.getpid(), session_id
        )
        raise
    else:
        logger.info("Server lifespan stopped pid=%s session=%s", os.getpid(), session_id)


def _resolve_cors_origins() -> list[str]:
    """Resolve allowed CORS origins.

    Defaults to common local frontend origins so localhost/127.0.0.1 host swaps
    don't trigger false "backend unreachable" errors in development.
    """
    default_cors_origins = ",".join(
        [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:4173",
            "http://127.0.0.1:4173",
        ]
    )
    raw = os.environ.get("CORS_ORIGINS", default_cors_origins).split(",")
    return [o.strip() for o in raw]


def _install_state(
    app: FastAPI,
    *,
    db_path: str,
    routine_dirs: list[tuple[Path, RoutineSource]] | None,
    global_cfg: GlobalConfig,
    auth_config: AuthConfig,
    spawn_agents: bool | None,
    artifact_project_root: Path | None,
) -> None:
    """Install every request-scoped dependency onto ``app.state``.

    Split out of ``create_app`` so that building an app is cheap once route
    registration is served from the route cache (see
    ``set_route_cache_enabled``). Everything here is cheap, and all of it is
    read late via ``request.app.state``.

    Always called on a freshly constructed app, so it never has to reconcile
    with pre-existing state.
    """
    engine = create_engine(db_path)
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.routine_dirs = routine_dirs or []
    app.state.global_config = global_cfg
    project_root = artifact_project_root or _project_root(Path.cwd())
    app.state.artifact_store = FilesystemArtifactStore(project_root / ".orchestrator" / "artifacts")
    app.state.artifact_root_resolver = ArtifactRootResolver(global_cfg.paths.get_repos_path())
    app.state.artifact_store_resolver = ArtifactStoreResolver(app.state.artifact_root_resolver)
    app.state.artifact_gc = ProjectArtifactGarbageCollector(app.state.artifact_root_resolver)

    # WebSocket connection manager (with optional batching)
    if global_cfg.websocket.batching_enabled:
        app.state.connection_manager = BatchingConnectionManager(
            batch_window=global_cfg.websocket.batch_window_seconds,
            batching_enabled=True,
        )
    else:
        app.state.connection_manager = ConnectionManager()

    # Registry of live per-execution graph MCP ASGI apps, populated by
    # GraphDispatchExecutor for the lifetime of one graph-node execution and
    # read by the /mcp-graph dispatcher mounted below. Created here (not in
    # _lifespan) because _mount_graph_mcp runs synchronously during create_app(),
    # before _lifespan ever executes — and test fixtures using ASGITransport
    # skip lifespan entirely.
    app.state.graph_mcp_registry = GraphMcpExecutionRegistry(
        require_auth=not auth_config.auth_disabled
    )

    app.state.auth_config = auth_config

    # Auto-discover agent packages and register their factories
    from orchestrator.runners import discover_agents

    discover_agents()

    # Agent tool detector — no quota agents at create_app() time.
    # Quota agents are registered in _lifespan (below), which only fires for
    # the live server — test fixtures using ASGITransport skip lifespan entirely.
    from orchestrator.runners import ToolDetector

    app.state.tool_detector = ToolDetector()

    # Shared lock manager (singleton for task-level pessimistic locking)
    from orchestrator.workflow.locks import InMemoryLockManager

    app.state.lock_manager = InMemoryLockManager()

    # Env file store (manages environment file snapshots)
    app.state.envfile_store = EnvFileStore()

    # Env file lifecycle (manages snapshots across run/task lifecycle)
    app.state.env_lifecycle = EnvFileLifecycle(app.state.envfile_store)

    # Test runner for review workbench test execution
    from orchestrator.git import TestRunner

    app.state.test_runner = TestRunner()

    # Create a preliminary service factory so background components (MCP handler,
    # executor) have a usable factory even in tests that skip the lifespan.
    # The lifespan will replace this with a fully-configured factory that includes
    # any signal_transport override injected by tests after create_app() returns.
    from orchestrator.api.deps import make_service_factory as _make_sf

    app.state.service_factory = _make_sf(
        connection_manager=app.state.connection_manager,
        lock_manager=app.state.lock_manager,
        global_config=global_cfg,
        env_lifecycle=app.state.env_lifecycle,
        artifact_gc=app.state.artifact_gc,
    )

    # In-memory tests without a repository can exercise graph lifecycle wiring.
    if spawn_agents is None:
        spawn_agents = db_path != ":memory:"
    app.state.graph_worktree_allow_missing_repository = not spawn_agents
    from orchestrator.graph_runtime import GraphWorktreePreparer

    app.state.graph_worktree_preparer = GraphWorktreePreparer(
        app.state.session_factory,
        app.state.service_factory,
        global_cfg,
        allow_missing_repository=not spawn_agents,
    )


# Compiled API route objects, keyed by the auth config they were built against.
# Only populated while the cache is enabled; see ``set_route_cache_enabled``.
_API_ROUTE_CACHE: dict[tuple[object, ...], list[APIRoute]] = {}
_route_cache_enabled = False


def set_route_cache_enabled(enabled: bool) -> None:
    """Cache compiled API routes across ``create_app`` calls (test suites only).

    Registering the API routers dominates ``create_app``: FastAPI compiles a
    dependency graph and a Pydantic field set per route, which costs far more
    than everything else the factory does. That work depends only on the auth
    config — never on the database, the cwd, or any other argument — and the
    compiled dependency topology and fields can be reused. Each route handler
    still captures its app's dependency override provider, so cache hits clone
    the route and bind a fresh handler to the receiving app.

    A suite that builds one app per test can therefore reuse compilation on a
    genuinely fresh ``FastAPI`` instance. Each app keeps its own state, its own
    database, and its own MCP mounts, and two apps can be alive at once without
    interfering — the caching is invisible apart from the time saved.

    The live server builds a single app, so this stays off in production.
    """
    global _route_cache_enabled
    _route_cache_enabled = enabled
    _API_ROUTE_CACHE.clear()


def _register_api_routers(app: FastAPI, require_auth: Any) -> None:
    """Register every API router on ``app``, guarded by ``require_auth``.

    This is the expensive half of ``create_app``: each route gets a compiled
    dependency graph and Pydantic field set. Kept as its own function so the
    result can be cached and grafted (see ``set_route_cache_enabled``).
    """
    from orchestrator.api.routers.agents import router as agents_router
    from orchestrator.api.routers.clarifications import router as clarifications_router
    from orchestrator.api.routers.config import router as config_router
    from orchestrator.api.routers.cost_rollup import router as cost_rollup_router
    from orchestrator.api.routers.envfiles import router as envfiles_router
    from orchestrator.api.routers.graph import router as graph_router
    from orchestrator.api.routers.model_profiles import router as model_profiles_router
    from orchestrator.api.routers.model_evaluation import router as model_evaluation_router
    from orchestrator.api.routers.model_evaluation_batch import (
        router as model_evaluation_batch_router,
    )
    from orchestrator.api.routers.repos import router as repos_router
    from orchestrator.api.routers.review import router as review_router
    from orchestrator.api.routers.routines import router as routines_router
    from orchestrator.api.routers.runners import (
        bridge_router as lmstudio_bridge_router,
        router as agent_runners_router,
    )
    from orchestrator.api.routers.runs import router as runs_router

    auth_deps = [Depends(require_auth)]
    app.include_router(agents_router, dependencies=auth_deps)
    app.include_router(agent_runners_router, dependencies=auth_deps)
    # Codex cannot send the API token; the bridge admits only local clients.
    app.include_router(lmstudio_bridge_router)
    app.include_router(clarifications_router, dependencies=auth_deps)
    app.include_router(config_router, dependencies=auth_deps)
    app.include_router(envfiles_router, dependencies=auth_deps)
    app.include_router(model_profiles_router, dependencies=auth_deps)
    app.include_router(repos_router, dependencies=auth_deps)
    app.include_router(review_router, dependencies=auth_deps)
    app.include_router(routines_router, dependencies=auth_deps)
    app.include_router(graph_router, dependencies=auth_deps)
    # This static route must precede the dynamic ``/api/runs/{run_id}`` routes.
    app.include_router(cost_rollup_router, dependencies=auth_deps)
    app.include_router(model_evaluation_router, dependencies=auth_deps)
    app.include_router(model_evaluation_batch_router, dependencies=auth_deps)
    app.include_router(runs_router, dependencies=auth_deps)


def _route_cache_key(auth_config: AuthConfig) -> tuple[object, ...]:
    """Key on what router registration bakes into the compiled routes.

    Only auth matters: ``include_router`` binds ``Depends(require_auth)`` built
    from this exact config into every route's dependency graph. CORS origins are
    middleware and mounts are rebuilt per app, so neither belongs here.
    """
    return (
        auth_config.auth_disabled,
        auth_config.jwt_secret,
        auth_config.jwt_algorithm,
        auth_config.token_expiry_hours,
    )


def create_app(
    db_path: str | None = None,
    routine_dirs: list[tuple[Path, RoutineSource]] | None = None,
    auth_disabled: bool | None = None,
    jwt_secret: str | None = None,
    spawn_agents: bool | None = None,
    global_config: GlobalConfig | None = None,
    artifact_project_root: Path | None = None,
    maintenance_mode: bool = False,
) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        db_path: Path to the SQLite database file. Falls back to global config,
            then ``"orchestrator.db"``.
        routine_dirs: Directories to scan for routines, with their source type.
            Falls back to global config ``routines.dirs``.
        auth_disabled: Whether to disable authentication. Defaults to True.
        jwt_secret: JWT signing secret. Auto-generated if empty when auth is enabled.
        spawn_agents: Test compatibility switch for allowing graph worktree
            preparation without a repository. Defaults to False for in-memory
            SQLite and True for file-backed databases.
        global_config: Optional pre-built global configuration. Falls back to
            loading from ``~/.orchestrator/config.yaml``.
        maintenance_mode: Disable execution and background maintenance; permit
            explicit operator discard while retaining source and artifacts.
        artifact_project_root: Main project checkout that owns graph artifacts.
            When omitted, resolve it from the current linked worktree.
    """
    # Load global config for defaults
    global_cfg = global_config or load_global_config()

    if db_path is None:
        db_path = global_cfg.database.path

    if routine_dirs is None and global_cfg.routines.dirs:
        routine_dirs = [(Path(d), RoutineSource.LOCAL) for d in global_cfg.routines.dirs]

    # Authentication. Resolved before the app is built because router
    # registration binds auth dependencies, so it selects the route table.
    auth_config = resolve_auth_config(auth_disabled=auth_disabled, jwt_secret=jwt_secret)
    cors_origins = _resolve_cors_origins()

    app = FastAPI(
        title="Orchestrator",
        version="0.1.0",
        lifespan=_lifespan,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )

    app.state.maintenance_mode = maintenance_mode
    if maintenance_mode:
        from starlette.responses import JSONResponse

        async def maintenance_writes(request: Any, call_next: Any) -> Any:
            allowed_delete = (
                request.method == "DELETE"
                and request.url.path.startswith("/api/runs/")
                and request.url.path.count("/") == 3
            )
            if request.method not in {"GET", "HEAD", "OPTIONS"} and not allowed_delete:
                return JSONResponse(
                    {"detail": "Maintenance mode permits only run deletion and reads"},
                    status_code=503,
                )
            return await call_next(request)

        app.middleware("http")(maintenance_writes)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Has-More", "X-Next-Position"],
    )

    _install_state(
        app,
        db_path=db_path,
        routine_dirs=routine_dirs,
        global_cfg=global_cfg,
        auth_config=auth_config,
        spawn_agents=spawn_agents,
        artifact_project_root=artifact_project_root,
    )

    if not auth_config.auth_disabled:
        token = create_token(auth_config)
        logger.info("Auth enabled. JWT secret: %s", auth_config.jwt_secret)
        logger.info("Auth enabled. Access token: %s", token)

    # Build auth dependencies
    require_auth = get_require_auth(auth_config)
    require_ws_auth = get_require_ws_auth(auth_config)

    register_error_handlers(app)

    cache_key = _route_cache_key(auth_config)
    cached_routes = _API_ROUTE_CACHE.get(cache_key) if _route_cache_enabled else None
    if cached_routes is not None:
        # Reuse expensive dependency graphs/fields while giving every app an
        # independent route handler and override provider. The original handler
        # closes over the app that compiled it, even for stateless dependencies.
        for cached_route in cached_routes:
            route = copy(cached_route)
            route.dependency_overrides_provider = app
            route.app = request_response(route.get_route_handler())
            app.router.routes.append(route)
    else:
        _register_api_routers(app, require_auth)
        if _route_cache_enabled:
            _API_ROUTE_CACHE[cache_key] = [
                route for route in app.router.routes if isinstance(route, APIRoute)
            ]

    # Mount per-execution graph MCP transport (with auth middleware)
    _mount_graph_mcp(app, auth_config, app.state.graph_mcp_registry)

    @app.get("/health")
    async def health() -> dict[str, str]:  # type: ignore[reportUnusedFunction]
        return {"status": "ok"}

    @app.websocket("/ws/runs/{run_id}")
    async def websocket_endpoint(  # type: ignore[reportUnusedFunction]
        websocket: WebSocket,
        run_id: str,
        _claims: dict[str, Any] | None = Depends(require_ws_auth),
    ) -> None:
        manager: ConnectionManager = app.state.connection_manager
        await manager.connect(run_id, websocket)
        try:
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            manager.disconnect(run_id, websocket)

    return app


def _mount_graph_mcp(
    app: FastAPI,
    auth_config: AuthConfig,
    graph_mcp_registry: GraphMcpExecutionRegistry,
) -> None:
    """Mount the per-execution graph MCP dispatcher with bearer-token auth."""
    from starlette.requests import Request as StarletteRequest
    from starlette.responses import JSONResponse
    from starlette.types import ASGIApp, Receive, Scope, Send

    from orchestrator.api.auth import InvalidTokenError, validate_token
    from orchestrator.api.mcp.graph_dispatcher import GraphMcpDispatcher

    graph_mcp_asgi = GraphMcpDispatcher(graph_mcp_registry)
    if auth_config.auth_disabled:
        app.mount("/mcp-graph", graph_mcp_asgi)  # type: ignore[arg-type]
    else:

        class _GraphMcpAuthMiddleware:
            """Authorize HTTP requests before dispatching graph MCP sessions."""

            def __init__(self, inner_app: ASGIApp) -> None:
                self.app = inner_app

            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                if scope["type"] == "http":
                    request = StarletteRequest(scope, receive, send)
                    auth_header = request.headers.get("authorization", "")
                    parts = auth_header.split(" ", 1)
                    if len(parts) != 2 or parts[0].lower() != "bearer":
                        response = JSONResponse(
                            status_code=401,
                            content={"detail": "Missing or invalid authorization header"},
                        )
                        await response(scope, receive, send)
                        return
                    try:
                        validate_token(auth_config, parts[1])
                    except InvalidTokenError:
                        if not graph_mcp_asgi.accepts_execution_bearer(scope, parts[1]):
                            response = JSONResponse(
                                status_code=401,
                                content={"detail": "Invalid token"},
                            )
                            await response(scope, receive, send)
                            return

                await self.app(scope, receive, send)

        app.mount("/mcp-graph", _GraphMcpAuthMiddleware(graph_mcp_asgi))  # type: ignore[arg-type]

    # Serve architecture documentation site as static files
    _docs_dir = Path(__file__).resolve().parent.parent.parent.parent / "docs" / "architecture-site"
    if _docs_dir.is_dir():
        app.mount("/docs", StaticFiles(directory=str(_docs_dir), html=True), name="docs")
