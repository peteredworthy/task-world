"""Review API endpoints: diff, file listing, commit history, prune, and test operations."""

import asyncio
import subprocess
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.api.deps import (
    get_connection_manager,
    get_event_emitter,
    get_graph_store,
    get_global_config,
    get_session,
    get_session_factory,
    get_test_runner,
    get_workflow_service,
)
from orchestrator.api.websocket import ConnectionManager
from orchestrator.api.schemas.review import (
    AgentResolveConflictsRequest,
    CommitEntry,
    ConflictBlock as ConflictBlockSchema,
    ConflictFile,
    ConflictResolutionRequest,
    ConflictResolutionResponse,
    DiffFileEntry,
    DiffResponse,
    MergeReadiness,
    PruneApplyResponse,
    PrunePreviewResponse,
    PruneSelection,
    RevertFileRequest,
    TestRunRequest,
    TestRunResponse,
    TestRunResult as TestRunResultSchema,
    TestSummary as TestSummarySchema,
)
from orchestrator.config.global_config import GlobalConfig
from orchestrator.config.models import RoutineConfig
from orchestrator.config.template_vars import resolve_plain_variables
from orchestrator.db import RunRepository, commit_with_event_outbox, create_wired_event_store_v2
from orchestrator.git import (
    BlockResolution as ConflictBlockResolution,
    CachedDiffOps,
    DiffOps,
    FileSelectionEntry,
    GitDiffOps,
    GitCommandError,
    LRUCache,
    TestRunResult,
    TestRunner,
    apply_prune,
    compute_selection_preview,
    get_branch_status,
    get_conflict_blocks,
    get_conflict_files,
    prune_hunks,
    prune_lines,
    resolve_conflict,
    revert_back_merge,
    revert_file,
)
from orchestrator.graph_runtime import (
    ConflictResolutionUnavailableError,
    GraphConflictResolutionJobs,
    GraphEventStore,
    ProcessQuiescenceError,
    require_review_runner_idle,
    require_review_worktree_idle,
)
from orchestrator.state.models import Run
from orchestrator.workflow import (
    BackMergeReverted,
    ConflictResolved,
    evaluate_merge_readiness_gates,
    PersistentEventEmitter,
    PruneApplied,
    TestRunCompleted,
    TestRunStarted,
    WorktreeMutationCoordinator,
)
from orchestrator.workflow.service import WorkflowService

router = APIRouter(prefix="/api/runs", tags=["review"])

_diff_ops: DiffOps = CachedDiffOps(
    next_layer=GitDiffOps(),
    cache=LRUCache(maxsize=256),
)


def _get_merge_base_sync(worktree_path: Path, source_branch: str) -> str:
    """Return the merge-base SHA between source_branch and HEAD."""
    result = subprocess.run(
        ["git", "merge-base", source_branch, "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return result.stdout.strip()
    # Fallback: use the first commit (no common ancestor)
    result = subprocess.run(
        ["git", "rev-list", "--max-parents=0", "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _try_get_merge_base_sync(worktree_path: Path, source_branch: str) -> str | None:
    """Best-effort merge-base lookup for a live source branch.

    Returns ``None`` when the branch cannot be resolved from this worktree.
    This lets review endpoints fall back to the stored branch snapshot for
    older runs or deleted source branches while still excluding back-merged
    upstream changes when the source branch is available.
    """
    result = subprocess.run(
        ["git", "merge-base", source_branch, "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return result.stdout.strip()
    return None


def _get_head_sha_sync(worktree_path: Path) -> str:
    """Return the HEAD commit SHA."""
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


async def _emit_committed(
    emitter: PersistentEventEmitter,
    session: AsyncSession,
    event: Any,
) -> None:
    await emitter.emit(event)
    await commit_with_event_outbox(session)


async def _emit_committed_with_session_factory(
    session_factory: async_sessionmaker[AsyncSession],
    connection_manager: ConnectionManager,
    event: Any,
) -> None:
    async with session_factory() as session:
        store = create_wired_event_store_v2(session)
        emitter = PersistentEventEmitter(store)

        def _on_event(persisted_event: Any) -> None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(connection_manager.broadcast_event(persisted_event))
            except RuntimeError:
                pass

        emitter.add_listener(_on_event)
        await _emit_committed(emitter, session, event)


async def _get_base_sha(run: Any, worktree_path: Path) -> str:
    """Return the base SHA for aggregate review diffs on this run.

    Prefer the *current* merge-base against the source branch when that branch
    still exists. This excludes upstream commits pulled in via back-merge from
    the review tab while still keeping the diff anchored to the branch point.

    If the source branch is unavailable (for example older runs after branch
    deletion), fall back to the stored source-branch snapshot captured at
    worktree creation time.
    """
    if run.source_branch:
        merge_base = await asyncio.to_thread(
            _try_get_merge_base_sync, worktree_path, run.source_branch
        )
        if merge_base:
            return merge_base
    if run.source_branch_sha:
        return run.source_branch_sha
    if not run.source_branch:
        raise HTTPException(
            status_code=409,
            detail="Run does not have a source branch configured",
        )
    return await asyncio.to_thread(_get_merge_base_sync, worktree_path, run.source_branch)


def _require_worktree(worktree_path_str: str | None) -> Path:
    """Validate worktree exists and return its Path. Raises HTTPException on failure."""
    if not worktree_path_str:
        raise HTTPException(
            status_code=409,
            detail="Run does not have a worktree configured",
        )
    worktree_path = Path(worktree_path_str)
    if not worktree_path.exists():
        raise HTTPException(
            status_code=409,
            detail="Run worktree path does not exist",
        )
    return worktree_path


async def _run_review_write[T](
    run_id: str,
    sessions: async_sessionmaker[AsyncSession],
    mutations: WorktreeMutationCoordinator,
    write: Callable[[Run, Path], Awaitable[T]],
) -> T:
    async with sessions() as session:
        run = await RunRepository(session).get(run_id)
    path = _require_worktree(run.worktree_path)

    async def write_owned() -> T:
        async with sessions() as session:
            current_run = await RunRepository(session).get(run_id)
        if current_run.worktree_path != run.worktree_path:
            raise HTTPException(status_code=409, detail="Run worktree changed while waiting")
        current_path = _require_worktree(current_run.worktree_path)
        await require_review_worktree_idle(sessions, run_id, str(current_path))
        return await write(current_run, current_path)

    try:
        # A live runner can hold the lock for its entire turn. Refuse known
        # conflicts immediately, then check fresh state under lock for writes.
        await require_review_runner_idle(sessions, run_id)
        return await mutations.run(path, write_owned)
    except ProcessQuiescenceError as exc:
        raise HTTPException(status_code=409, detail=f"Worktree ownership conflict: {exc}") from exc
    except GitCommandError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/{run_id}/review/diff", response_model=DiffResponse)
async def get_diff(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    scope: str = Query(
        default="aggregate",
        description="Diff scope: 'aggregate' (full branch), 'commit' (single commit), or 'task'",
    ),
    ref: str | None = Query(
        default=None,
        description="Commit SHA for 'commit' scope, or end commit SHA for 'task' scope",
    ),
    context_lines: int = Query(default=3, ge=0, description="Number of context lines"),
) -> DiffResponse:
    """Return unified diff for a run branch.

    Scopes:
    - aggregate (default): full diff from source branch merge-base to HEAD
    - commit: diff for a single commit (requires ref=<sha>)
    - task: diff for a commit range from merge-base to ref
    """
    if scope not in ("aggregate", "commit", "task"):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid scope '{scope}'. Valid options: aggregate, commit, task",
        )

    run = await service.get_run(run_id)
    worktree_path = _require_worktree(run.worktree_path)

    try:
        if scope == "commit":
            if not ref:
                raise HTTPException(
                    status_code=400,
                    detail="'ref' query parameter is required for commit scope",
                )
            diff_text = await _diff_ops.get_commit_diff(worktree_path, ref)
        else:
            base_sha, head_sha = await asyncio.gather(
                _get_base_sha(run, worktree_path),
                asyncio.to_thread(_get_head_sha_sync, worktree_path),
            )
            if scope == "task" and ref:
                # Support explicit "{start}..{end}" range or legacy single-SHA (uses base)
                if ".." in ref:
                    start_sha, end_sha = ref.split("..", 1)
                    diff_text = await _diff_ops.get_task_diff(worktree_path, start_sha, end_sha)
                else:
                    diff_text = await _diff_ops.get_task_diff(worktree_path, base_sha, ref)
            else:
                diff_text = await _diff_ops.get_branch_diff(worktree_path, base_sha, head_sha)
    except GitCommandError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return DiffResponse(diff=diff_text, scope=scope)


@router.get("/{run_id}/review/diff/files", response_model=list[DiffFileEntry])
async def get_diff_files(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    scope: str = Query(default="aggregate", description="Diff scope: 'aggregate' or 'task'"),
    ref: str | None = Query(
        default=None,
        description="For 'task' scope: '{start_sha}..{end_sha}' commit range",
    ),
) -> list[DiffFileEntry]:
    """Return list of modified files with change stats for a run branch.

    Scopes:
    - aggregate (default): all files changed from source branch merge-base to HEAD
    - task: files changed in a specific commit range (requires ref='{start}..{end}')
    """
    if scope not in ("aggregate", "task"):
        raise HTTPException(
            status_code=422,
            detail=f"Invalid scope '{scope}'. Valid options: aggregate, task",
        )

    run = await service.get_run(run_id)
    worktree_path = _require_worktree(run.worktree_path)

    try:
        if scope == "task" and ref:
            # Parse "{start}..{end}" range format
            if ".." not in ref:
                raise HTTPException(
                    status_code=400,
                    detail="'ref' must be in '{start_sha}..{end_sha}' format for task scope",
                )
            start_sha, end_sha = ref.split("..", 1)
            modified_files = await _diff_ops.get_modified_files(worktree_path, start_sha, end_sha)
        else:
            base_sha, head_sha = await asyncio.gather(
                _get_base_sha(run, worktree_path),
                asyncio.to_thread(_get_head_sha_sync, worktree_path),
            )
            modified_files = await _diff_ops.get_modified_files(worktree_path, base_sha, head_sha)
    except GitCommandError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return [
        DiffFileEntry(
            path=f.path,
            status=f.status.value,
            additions=f.additions,
            deletions=f.deletions,
        )
        for f in modified_files
    ]


@router.get("/{run_id}/review/commits", response_model=list[CommitEntry])
async def get_commits(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> list[CommitEntry]:
    """Return commit history for a run branch from source branch SHA to HEAD."""
    run = await service.get_run(run_id)
    worktree_path = _require_worktree(run.worktree_path)

    try:
        base_sha, head_sha = await asyncio.gather(
            _get_base_sha(run, worktree_path),
            asyncio.to_thread(_get_head_sha_sync, worktree_path),
        )
        commits = await _diff_ops.get_commit_log(worktree_path, base_sha, head_sha)
    except GitCommandError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return [
        CommitEntry(
            sha=c.sha,
            short_sha=c.short_sha,
            message=c.message,
            author=c.author,
            timestamp=c.timestamp,
        )
        for c in commits
    ]


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/prune/preview
# ---------------------------------------------------------------------------


@router.post("/{run_id}/review/prune/preview", response_model=PrunePreviewResponse)
async def prune_preview(
    run_id: str,
    body: PruneSelection,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> PrunePreviewResponse:
    """Preview the result of a prune selection without modifying the worktree."""
    run = await service.get_run(run_id)
    worktree_path = _require_worktree(run.worktree_path)

    try:
        base_sha = await _get_base_sha(run, worktree_path)
        entries = [
            FileSelectionEntry(
                path=fp.path,
                mode=fp.mode,
                hunk_indices=fp.hunks,
                line_ranges=[(lr.start, lr.end) for lr in fp.lines] if fp.lines else None,
            )
            for fp in body.files
        ]
        stats = await compute_selection_preview(worktree_path, entries, base_sha)
    except GitCommandError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return PrunePreviewResponse(
        resulting_diff=stats.resulting_diff,
        files_affected=stats.files_affected,
        hunks_removed=stats.hunks_removed,
        lines_removed=stats.lines_removed,
    )


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/prune/apply
# ---------------------------------------------------------------------------


@router.post("/{run_id}/review/prune/apply", response_model=PruneApplyResponse)
async def prune_apply(
    run_id: str,
    body: PruneSelection,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    mutations: Annotated[WorktreeMutationCoordinator, Depends()],
    emitter: Annotated[PersistentEventEmitter, Depends(get_event_emitter)],
) -> PruneApplyResponse:
    """Apply prune selections and create a dedicated commit for auditability."""
    # Separate selections by mode
    file_paths = [fp.path for fp in body.files if fp.mode == "file"]
    hunk_files = [fp for fp in body.files if fp.mode == "hunk" and fp.hunks]
    line_files = [fp for fp in body.files if fp.mode == "line" and fp.lines]

    async def apply_owned(run: Run, worktree_path: Path) -> PruneApplyResponse:
        base_sha = await _get_base_sha(run, worktree_path)
        if not file_paths and not hunk_files and not line_files:
            raise HTTPException(status_code=400, detail="No valid prune selections provided")
        total_files = 0
        total_hunks = 0
        total_lines = 0
        last_commit_sha = ""

        # File-level: batch into a single commit
        if file_paths:
            commit_sha, stats = await apply_prune(
                worktree_path,
                file_paths,
                base_sha,
                message="prune: remove selected changes",
            )
            last_commit_sha = commit_sha
            total_files += stats.files_affected
            total_hunks += stats.hunks_removed
            total_lines += stats.lines_removed

        # Hunk-level: one commit per file
        for fp in hunk_files:
            commit_sha, stats = await prune_hunks(
                worktree_path,
                fp.path,
                base_sha,
                fp.hunks or [],  # type: ignore[arg-type]
                message="prune: remove selected hunks",
            )
            last_commit_sha = commit_sha
            total_files += stats.files_affected
            total_hunks += stats.hunks_removed
            total_lines += stats.lines_removed

        # Line-level: one commit per file
        for fp in line_files:
            line_ranges = [(lr.start, lr.end) for lr in (fp.lines or [])]
            commit_sha, stats = await prune_lines(
                worktree_path,
                fp.path,
                base_sha,
                line_ranges,
                message="prune: remove selected lines",
            )
            last_commit_sha = commit_sha
            total_files += stats.files_affected
            total_hunks += stats.hunks_removed
            total_lines += stats.lines_removed

        # Log PRUNE_APPLIED event
        await _emit_committed(
            emitter,
            session,
            PruneApplied(
                timestamp=datetime.now(timezone.utc),
                run_id=run_id,
                event_type="prune_applied",
                commit_sha=last_commit_sha,
                files_affected=total_files,
                hunks_removed=total_hunks,
                lines_removed=total_lines,
            ),
        )

        event_id = str(uuid.uuid4())
        return PruneApplyResponse(
            commit_sha=last_commit_sha,
            files_affected=total_files,
            hunks_removed=total_hunks,
            lines_removed=total_lines,
            event_id=event_id,
        )

    return await _run_review_write(run_id, session_factory, mutations, apply_owned)


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/revert-file
# ---------------------------------------------------------------------------


@router.post("/{run_id}/review/revert-file")
async def revert_file_endpoint(
    run_id: str,
    body: RevertFileRequest,
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    mutations: Annotated[WorktreeMutationCoordinator, Depends()],
) -> dict[str, str]:
    """Revert a single file to its base-branch state and create a commit."""

    async def revert_owned(run: Run, worktree_path: Path) -> dict[str, str]:
        base_sha = await _get_base_sha(run, worktree_path)
        commit_sha = await revert_file(worktree_path, body.file_path, base_sha)
        return {
            "commit_sha": commit_sha,
            "file_path": body.file_path,
            "reverted_to": base_sha,
        }

    return await _run_review_write(run_id, session_factory, mutations, revert_owned)


# ---------------------------------------------------------------------------
# Helpers for test execution
# ---------------------------------------------------------------------------


def _get_auto_verify_commands(run_embedded: dict[str, Any] | None) -> list[str]:
    """Collect all auto_verify commands from every task in the routine.

    Returns a flat list of shell command strings. Returns an empty list if
    the routine has no auto_verify items configured.
    """
    if run_embedded is None:
        return []
    routine_config = RoutineConfig.model_validate(run_embedded)
    cmds: list[str] = []
    for step in routine_config.steps:
        for task in step.tasks:
            for item in task.auto_verify.items:
                cmds.append(item.cmd)
    return cmds


def _test_result_to_schema(result: TestRunResult) -> TestRunResultSchema:
    """Convert an internal TestRunResult to the API schema model."""
    summary: TestSummarySchema | None = None
    if result.summary is not None:
        summary = TestSummarySchema(
            total=result.summary.total,
            passed=result.summary.passed,
            failed=result.summary.failed,
            skipped=result.summary.skipped,
        )
    return TestRunResultSchema(
        test_run_id=result.test_run_id,
        status=result.status,
        summary=summary,
        log_output=result.log_output,
        duration_ms=result.duration_ms,
        started_at=result.started_at,
        completed_at=result.completed_at,
    )


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/test
# ---------------------------------------------------------------------------


@router.post("/{run_id}/review/test", response_model=TestRunResponse, status_code=202)
async def start_test_run(
    run_id: str,
    body: TestRunRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    connection_manager: Annotated[ConnectionManager, Depends(get_connection_manager)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    emitter: Annotated[PersistentEventEmitter, Depends(get_event_emitter)],
    test_runner: Annotated[TestRunner, Depends(get_test_runner)],
) -> TestRunResponse:
    """Start async test execution using the routine's auto_verify commands.

    Returns immediately with a test_run_id. Use GET /review/test/{test_run_id}
    to poll for results.
    """
    run = await service.get_run(run_id)
    worktree_path = _require_worktree(run.worktree_path)

    # Validate that auto_verify commands are configured
    commands = _get_auto_verify_commands(run.routine_embedded)
    if not commands:
        raise HTTPException(
            status_code=422,
            detail="No auto_verify commands configured in the routine",
        )
    commands = [resolve_plain_variables(cmd, run.config) for cmd in commands]

    # Prevent concurrent test runs for the same run
    if test_runner.is_running(run_id):
        raise HTTPException(
            status_code=409,
            detail="A test run is already in progress for this run",
        )

    # Prepare completion callback to emit TEST_RUN_COMPLETED event
    async def _on_complete(result: TestRunResult) -> None:
        await _emit_committed_with_session_factory(
            session_factory,
            connection_manager,
            TestRunCompleted(
                timestamp=datetime.now(timezone.utc),
                run_id=run_id,
                event_type="test_run_completed",
                test_run_id=result.test_run_id,
                status=result.status,
                duration_ms=result.duration_ms,
            ),
        )

    test_run_id = await test_runner.start_test_run(
        run_id=run_id,
        worktree_path=str(worktree_path),
        commands=commands,
        on_complete=_on_complete,
    )

    # Log TEST_RUN_STARTED event
    await _emit_committed(
        emitter,
        session,
        TestRunStarted(
            timestamp=datetime.now(timezone.utc),
            run_id=run_id,
            event_type="test_run_started",
            test_run_id=test_run_id,
        ),
    )

    return TestRunResponse(test_run_id=test_run_id, status="running")


# ---------------------------------------------------------------------------
# GET /api/runs/{run_id}/review/test/{test_run_id}
# ---------------------------------------------------------------------------


@router.get("/{run_id}/review/test/{test_run_id}", response_model=TestRunResultSchema)
async def get_test_run(
    run_id: str,
    test_run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    test_runner: Annotated[TestRunner, Depends(get_test_runner)],
) -> TestRunResultSchema:
    """Return the current status and results of a test run."""
    # Validate run exists (raises 404 if not found)
    await service.get_run(run_id)

    try:
        result = await test_runner.get_test_result(test_run_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"Test run {test_run_id!r} not found",
        )

    return _test_result_to_schema(result)


# ---------------------------------------------------------------------------
# Conflict resolution helpers
# ---------------------------------------------------------------------------


def _find_merge_commit_sync(worktree_path: Path) -> str | None:
    """Return HEAD SHA if it is a merge commit (has ≥ 2 parents), else None."""
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%P", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=True,
        )
        parents = result.stdout.strip().split()
        if len(parents) >= 2:
            sha = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            return sha
    except subprocess.CalledProcessError:
        pass
    return None


# ---------------------------------------------------------------------------
# GET /api/runs/{run_id}/review/conflicts
# ---------------------------------------------------------------------------


@router.get("/{run_id}/review/conflicts", response_model=list[ConflictFile])
async def get_conflicts(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> list[ConflictFile]:
    """Return all files with unresolved merge conflicts, including structured block details."""
    run = await service.get_run(run_id)
    worktree_path = _require_worktree(run.worktree_path)

    try:
        conflict_file_paths = await get_conflict_files(worktree_path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    try:
        blocks_list = await asyncio.gather(
            *[get_conflict_blocks(worktree_path, fp) for fp in conflict_file_paths]
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return [
        ConflictFile(
            path=file_path,
            status="unresolved",
            block_count=len(blocks),
            blocks=[
                ConflictBlockSchema(
                    index=b.index,
                    ours_content=b.ours_content,
                    theirs_content=b.theirs_content,
                    base_content=b.base_content,
                )
                for b in blocks
            ],
        )
        for file_path, blocks in zip(conflict_file_paths, blocks_list)
    ]


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/conflicts/agent-resolve
# NOTE: This route must be defined before the {file_path:path}/resolve route
#       so the literal segment "agent-resolve" is not captured as a file path.
# ---------------------------------------------------------------------------


@router.post("/{run_id}/review/conflicts/agent-resolve", status_code=202)
async def agent_resolve_conflicts(
    run_id: str,
    body: AgentResolveConflictsRequest,
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> dict[str, str]:
    """Queue one durable auxiliary graph job while the run remains paused."""
    try:
        job = await GraphConflictResolutionJobs(session_factory).request(
            run_id, body.agent_runner_type, body.agent_runner_config
        )
    except ConflictResolutionUnavailableError as exc:
        status = 404 if str(exc) == "Run not found" else 409
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    return {"job_id": job.job_id, "status": job.status}


@router.get("/{run_id}/review/conflicts/agent-resolve")
async def get_latest_agent_resolve_conflicts_job(
    run_id: str,
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> dict[str, Any] | None:
    job = await GraphConflictResolutionJobs(session_factory).latest(run_id)
    return job.model_dump(mode="json") if job is not None else None


@router.get("/{run_id}/review/conflicts/agent-resolve/{job_id}")
async def get_agent_resolve_conflicts_job(
    run_id: str,
    job_id: str,
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> dict[str, Any]:
    job = await GraphConflictResolutionJobs(session_factory).get(run_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Conflict-resolution job not found")
    return job.model_dump(mode="json")


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/conflicts/{file_path:path}/resolve
# ---------------------------------------------------------------------------


@router.post(
    "/{run_id}/review/conflicts/{file_path:path}/resolve",
    response_model=ConflictResolutionResponse,
)
async def resolve_conflict_endpoint(
    run_id: str,
    file_path: str,
    body: ConflictResolutionRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    emitter: Annotated[PersistentEventEmitter, Depends(get_event_emitter)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> ConflictResolutionResponse:
    """Apply per-block resolutions for a conflict file.

    Each resolution specifies a block_index and a choice of 'ours', 'theirs',
    or 'manual' (with manual_content required for the manual choice).
    The file is written with conflict markers removed and staged with git add.
    """
    if await GraphConflictResolutionJobs(session_factory).has_active(run_id):
        raise HTTPException(status_code=409, detail="Conflict-resolution agent owns this worktree")
    run = await service.get_run(run_id)
    worktree_path = _require_worktree(run.worktree_path)

    # Validate the file actually has conflicts
    try:
        conflict_file_paths = await get_conflict_files(worktree_path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    if file_path not in conflict_file_paths:
        raise HTTPException(
            status_code=404,
            detail=f"File {file_path!r} is not an unresolved conflict file",
        )

    # Validate resolution choices
    for res in body.resolutions:
        if res.choice not in ("ours", "theirs", "manual"):
            raise HTTPException(
                status_code=422,
                detail=f"Invalid choice {res.choice!r} for block {res.block_index}; "
                "must be 'ours', 'theirs', or 'manual'",
            )
        if res.choice == "manual" and not res.manual_content:
            raise HTTPException(
                status_code=422,
                detail=f"manual_content is required when choice is 'manual' (block {res.block_index})",
            )

    # Apply the resolutions
    resolutions = [
        ConflictBlockResolution(
            block_index=r.block_index,
            choice=r.choice,
            manual_content=r.manual_content,
        )
        for r in body.resolutions
    ]
    try:
        await resolve_conflict(worktree_path, file_path, resolutions)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    # Count remaining conflict files
    try:
        remaining_files = await get_conflict_files(worktree_path)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    remaining_conflicts = len(remaining_files)

    await _emit_committed(
        emitter,
        session,
        ConflictResolved(
            timestamp=datetime.now(timezone.utc),
            run_id=run_id,
            event_type="conflict_resolved",
            file_path=file_path,
            remaining_conflicts=remaining_conflicts,
        ),
    )

    return ConflictResolutionResponse(
        path=file_path,
        status="resolved",
        remaining_conflicts=remaining_conflicts,
    )


async def compute_readiness(
    run: Run,
    repo_path: Path,
    test_runner: TestRunner,
    graph_store: GraphEventStore,
    conflict_jobs: GraphConflictResolutionJobs | None = None,
) -> MergeReadiness:
    """Evaluate all four merge readiness gates and return aggregate result.

    Gates:
    - clean_merge: merge prediction is clean (no predicted conflicts)
    - no_unresolved_conflicts: no unresolved conflict files in worktree
    - tests_pass: most recent test run passed (or no tests configured)
    - no_active_jobs: no running agent or test jobs
    """
    can_merge_cleanly: bool | None = None
    predicted_conflict_count = 0
    if not run.source_branch:
        can_merge_cleanly = None
    else:
        run_branch = f"orchestrator/run-{run.id}"
        try:
            status = await asyncio.to_thread(
                get_branch_status, repo_path, run_branch, run.source_branch
            )
            can_merge_cleanly = status.can_merge_cleanly
            predicted_conflict_count = status.predicted_conflict_count
        except Exception:
            can_merge_cleanly = None

    worktree_path: Path | None = Path(run.worktree_path) if run.worktree_path else None
    worktree_available = worktree_path is not None and worktree_path.exists()
    unresolved_conflict_count: int | None = None
    if worktree_available and worktree_path is not None:
        try:
            conflict_files = await get_conflict_files(worktree_path)
            unresolved_conflict_count = len(conflict_files)
        except Exception:
            unresolved_conflict_count = None

    commands = _get_auto_verify_commands(run.routine_embedded)
    tests_running = test_runner.is_running(run.id)
    last_result = None if tests_running else test_runner.get_last_result_for_run(run.id)
    graph_digest = await graph_store.read_evidence_digest_read_model(run.id, max_nodes=1)
    agent_running = graph_digest.active_lease_count > 0 or (
        conflict_jobs is not None and await conflict_jobs.has_active(run.id)
    )

    return evaluate_merge_readiness_gates(
        source_branch_configured=bool(run.source_branch),
        can_merge_cleanly=can_merge_cleanly,
        predicted_conflict_count=predicted_conflict_count,
        worktree_available=worktree_available,
        unresolved_conflict_count=unresolved_conflict_count,
        auto_verify_configured=bool(commands),
        tests_running=tests_running,
        last_test_status=last_result.status if last_result is not None else None,
        agent_running=agent_running,
    )


# ---------------------------------------------------------------------------
# GET /api/runs/{run_id}/review/merge-readiness
# ---------------------------------------------------------------------------


@router.get("/{run_id}/review/merge-readiness", response_model=MergeReadiness)
async def get_merge_readiness(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    test_runner: Annotated[TestRunner, Depends(get_test_runner)],
    graph_store: Annotated[GraphEventStore, Depends(get_graph_store)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> MergeReadiness:
    """Return merge readiness by evaluating all four gates.

    Gates:
    - clean_merge: merge prediction is clean (no predicted conflicts)
    - no_unresolved_conflicts: no unresolved conflict files
    - tests_pass: most recent test run passed (or no tests configured)
    - no_active_jobs: no running agent or test jobs
    """
    run = await service.get_run(run_id)
    repo_path = config.paths.get_repos_path() / run.repo_name
    return await compute_readiness(
        run, repo_path, test_runner, graph_store, GraphConflictResolutionJobs(session_factory)
    )


# ---------------------------------------------------------------------------
# POST /api/runs/{run_id}/review/revert-back-merge
# ---------------------------------------------------------------------------


@router.post("/{run_id}/review/revert-back-merge")
async def revert_back_merge_endpoint(
    run_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    emitter: Annotated[PersistentEventEmitter, Depends(get_event_emitter)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> dict[str, str]:
    """Revert the last back merge commit.

    The HEAD commit must be a merge commit created by a previous back-merge
    operation. Returns the SHA of the revert commit and the new HEAD.
    """
    if await GraphConflictResolutionJobs(session_factory).has_active(run_id):
        raise HTTPException(status_code=409, detail="Conflict-resolution agent owns this worktree")
    run = await service.get_run(run_id)
    worktree_path = _require_worktree(run.worktree_path)

    merge_sha = await asyncio.to_thread(_find_merge_commit_sync, worktree_path)
    if not merge_sha:
        raise HTTPException(
            status_code=409,
            detail="No back merge commit found to revert; HEAD is not a merge commit",
        )

    try:
        result = await asyncio.to_thread(revert_back_merge, worktree_path, merge_sha)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    await _emit_committed(
        emitter,
        session,
        BackMergeReverted(
            timestamp=datetime.now(timezone.utc),
            run_id=run_id,
            event_type="back_merge_reverted",
            reverted_commit=result.reverted_commit,
            new_head=result.new_head,
        ),
    )

    return {"reverted_commit": result.reverted_commit, "new_head": result.new_head}
