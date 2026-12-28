"""Run API endpoints."""

import asyncio
import json
import logging
import secrets
from uuid import uuid4
from tempfile import TemporaryDirectory
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal, cast

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy import and_, exists, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from orchestrator.api.deps import (
    ReliablePlanQualifier,
    get_codex_models_fn,
    get_reliable_plan_qualifier,
    get_graph_store,
    get_graph_run_lifecycle_service,
    get_event_emitter,
    get_event_store_v2,
    get_global_config,
    get_routine_dirs,
    get_session,
    get_session_factory,
    get_test_runner,
    get_workflow_service,
    get_maintenance_mode,
)
from orchestrator.envfiles.resolution import resolve_env_specs
from orchestrator.git import BranchStatus, dirty_paths, get_head_tree
from orchestrator.git import TestRunner
from orchestrator.api.schemas.activity import ActivityEvent, ActivityResponse
from orchestrator.api.routers.model_evaluation import get_evaluation_clock
from orchestrator.api.program_launch import (
    CodingGrant,
    freeze_program,
    launch_identity,
    program_assignments,
    require_executables,
)
from orchestrator.runners import AgentNotFoundError, seed_default_agents
from orchestrator.config import CodingProgram
from orchestrator.api.schemas.runs import (
    BackMergeResponse,
    BranchStatusResponse,
    CreateRunRequest,
    MergeBackRequest,
    MergeBackResponse,
    MergeDispositionSnapshot,
    MergeReadinessSnapshot,
    PauseRunRequest,
    ReliablePlanQualificationRequest,
    ResumeRunRequest,
    RunEvidenceDigestResponse,
    RunListResponse,
    FleetRunListResponse,
    RunActionAvailability,
    RunResponse,
    RunTraceResponse,
    RunTraceExecution,
    get_agent_runner_display_name,
    get_agent_runner_icon,
)
from orchestrator.api.presenters import (
    compute_run_metrics,
    graph_step_summaries,
)
from orchestrator.api.presenters.runs import token_usage_to_schema
from orchestrator.api.presenters.graph_readback import graph_run_labels
from orchestrator.api.presenters.evidence_digest import build_run_evidence_digest_response
from orchestrator.config.enums import (
    AgentRunnerType,
    RoutineSource,
    RunStatus,
)
from orchestrator.config.global_config import GlobalConfig
from orchestrator.config.models import RoutineConfig
from orchestrator.db import (
    ReliablePlanQualificationRepository,
    EventV2Model,
    RunModel,
    create_wired_event_store_v2,
)
from orchestrator.db import SqliteEventStore
from orchestrator.graph import (
    EventEnvelope,
    RELIABLE_PLAN_SCENARIO_ID,
    ReliablePlanEvaluationArm,
    ReliablePlanQualificationGrant,
    canonical_reliable_plan_scenario_manifest,
    reliable_plan_assignment_carrier,
    task_region_id,
    validate_graph_routine,
)
from orchestrator.graph_runtime import (
    GraphConflictResolutionJobs,
    GraphEventStore,
    GraphReadModelUnavailable,
    GraphRunLifecycleService,
    GraphTaskProgressValue,
    GraphTaskUnitProgressValue,
    GraphRunLifecycleView,
    read_graph_lifecycle_view,
    read_graph_execution_history,
    refuse_committed_secrets,
    run_file_state_policy,
    consume_reliable_plan_qualification,
    has_caller_supplied_reliable_plan_authorization,
    issue_reliable_plan_qualification,
    sealed_reliable_plan_run_authorization,
    EVALUATION_AUTHORIZATION_KEY,
    EvaluationAdmissionError,
    consume_evaluation_case,
    validate_bound_evaluation_run,
)
from orchestrator.db import ReliablePlanQualificationReferenceError
from orchestrator.graph_runtime import GraphResumeConfirmationRequiredError
from orchestrator.graph_runtime.store import GRAPH_AGGREGATE_PREFIX, graph_aggregate_id
from orchestrator.db import commit_with_event_outbox
from orchestrator.config import (
    RoutineNotFoundError,
    discover_routines,
    get_routine_version,
    load_routine_from_path,
)
from orchestrator.state.factory import create_run_from_routine
from orchestrator.state.models import Run
from orchestrator.workflow import (
    PersistentEventEmitter,
    RunMergeBackCompleted,
)
from orchestrator.runners import (
    is_graph_capable_configuration,
    validate_codex_model_selection,
)
from orchestrator.workflow.service import WorkflowService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/runs", tags=["runs"])


async def _merge_receipt_payload(
    session: AsyncSession,
    run_id: str,
    *,
    event_type: str,
    commit_type: str | None = None,
) -> dict[str, Any] | None:
    """Return the newest durable receipt matching an event and optional commit type."""
    statement = (
        select(EventV2Model.payload)
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == event_type,
        )
        .order_by(EventV2Model.position.desc())
    )
    if commit_type is not None:
        statement = statement.where(
            func.json_extract(EventV2Model.payload, "$.commit_type") == commit_type
        )
    result = await session.execute(statement.limit(1))
    payload = result.scalar_one_or_none()
    if payload is None:
        return None
    decoded = json.loads(payload)
    return cast(dict[str, Any], decoded) if isinstance(decoded, dict) else None


def _resolve_merge_disposition(
    *,
    run_status: RunStatus | str,
    ahead_count: int,
    behind_count: int,
    can_merge_cleanly: bool,
    has_conflicts: bool,
    dirty_paths_count: int,
    finalization_receipt: dict[str, Any] | None,
    merge_receipt: dict[str, Any] | None,
    finalized_tree_matches: bool = True,
) -> MergeDispositionSnapshot:
    """Classify branch state without equating an empty diff to a completed merge."""
    if merge_receipt is not None:
        merge_commit = merge_receipt.get("merge_commit")
        return MergeDispositionSnapshot(
            status="merged",
            reason="A durable merge-back receipt confirms this run was accepted into its source branch.",
            merge_commit=merge_commit if isinstance(merge_commit, str) else None,
        )
    status_value = run_status.value if isinstance(run_status, RunStatus) else run_status
    if status_value == "finalizing":
        return MergeDispositionSnapshot(
            status="unfinalized",
            reason="Graph completion is awaiting its durable finalization receipt.",
        )
    if status_value != RunStatus.COMPLETED.value:
        return MergeDispositionSnapshot(
            status="blocked",
            reason=f"Run is {status_value}; only completed, finalized runs can be merged back.",
        )
    if finalization_receipt is None:
        return MergeDispositionSnapshot(
            status="unfinalized",
            reason="Run completion has no durable finalization receipt, so merge-back is not safe.",
        )
    if not finalized_tree_matches:
        return MergeDispositionSnapshot(
            status="blocked",
            reason="Run branch tree differs from the accepted graph content recorded at finalization.",
        )
    if dirty_paths_count:
        return MergeDispositionSnapshot(
            status="dirty",
            reason=(
                f"Run worktree has {dirty_paths_count} uncommitted change(s) after finalization; "
                "finalize or discard them before merge-back."
            ),
        )
    if has_conflicts or not can_merge_cleanly:
        return MergeDispositionSnapshot(
            status="blocked",
            reason="Run branch cannot be merged cleanly into its source branch.",
        )
    if behind_count:
        return MergeDispositionSnapshot(
            status="blocked",
            reason=f"Run branch is {behind_count} commit(s) behind its source branch.",
        )
    if ahead_count == 0:
        return MergeDispositionSnapshot(
            status="no_changes",
            reason="Finalization is complete, but the run branch has no commits to merge back.",
        )
    return MergeDispositionSnapshot(
        status="ready",
        reason=f"Finalization is complete and {ahead_count} commit(s) are ready to merge back.",
    )


async def _get_merge_disposition(
    session: AsyncSession,
    *,
    run: Run,
    status: BranchStatus,
) -> MergeDispositionSnapshot:
    """Resolve a run's disposition from durable receipts plus current git state."""
    finalization_receipt = await _merge_receipt_payload(
        session,
        run.id,
        event_type="run_worktree_commit_completed",
        commit_type="graph_run_finalization",
    )
    merge_receipt = await _merge_receipt_payload(
        session,
        run.id,
        event_type="run_merge_back_completed",
    )
    accepted_tree_sha = (
        finalization_receipt.get("accepted_tree_sha") if finalization_receipt is not None else None
    )
    finalized_tree_matches = True
    if isinstance(accepted_tree_sha, str):
        current_tree_sha = (
            await asyncio.to_thread(get_head_tree, Path(run.worktree_path))
            if run.worktree_path
            else None
        )
        finalized_tree_matches = current_tree_sha == accepted_tree_sha
    uncommitted: set[str] = dirty_paths(run.worktree_path) if run.worktree_path else set()
    return _resolve_merge_disposition(
        run_status=(await read_graph_lifecycle_view(session, run.id)).status,
        ahead_count=status.ahead_count,
        behind_count=status.behind_count,
        can_merge_cleanly=status.can_merge_cleanly,
        has_conflicts=status.has_conflicts,
        dirty_paths_count=len(uncommitted),
        finalization_receipt=finalization_receipt,
        merge_receipt=merge_receipt,
        finalized_tree_matches=finalized_tree_matches,
    )


ActivityPayloadMode = Literal["summary", "full"]
DEFAULT_ACTIVITY_LIMIT = 50
MAX_ACTIVITY_LIMIT = 200
ACTIVITY_SUMMARY_MAX_STRING_CHARS = 500
ACTIVITY_SUMMARY_MAX_LIST_ITEMS = 10
ACTIVITY_SUMMARY_MAX_DEPTH = 3
AGENT_OUTPUT_PREVIEW_LINES = 3

_HEAVY_ACTIVITY_PAYLOAD_KEYS = {
    "action_log",
    "agent_output",
    "attempt_snapshots",
    "builder_prompt",
    "messages",
    "output_lines",
    "prompt",
    "raw_output",
    "traceback",
    "transcript",
    "verifier_prompt",
}


def _is_codex_runner(runner_type: AgentRunnerType, config: dict[str, Any]) -> bool:
    """Return True when the runner type and config identify a Codex runner."""
    if runner_type == AgentRunnerType.CODEX_SERVER:
        return True
    if runner_type == AgentRunnerType.CLI_SUBPROCESS:
        return Path(str(config.get("command", ""))).name.lower() == "codex"
    return False


def _uses_lmstudio_codex(config: dict[str, Any]) -> bool:
    """Return whether a Codex run resolves models through LM Studio."""
    return str(config.get("local_provider", "")).lower() == "lmstudio"


async def _graph_backed_run_ids(session: AsyncSession, run_ids: list[str]) -> set[str]:
    if not run_ids:
        return set()

    query = (
        select(EventV2Model.aggregate_id, func.max(EventV2Model.version).label("position"))
        .where(EventV2Model.aggregate_id.in_([graph_aggregate_id(r) for r in run_ids]))
        .group_by(EventV2Model.aggregate_id)
    )
    result = await session.execute(query)
    return _graph_backed_run_ids_from_rows(result.all())


def _graph_backed_run_ids_from_rows(rows: Any) -> set[str]:
    return {
        aggregate_id.removeprefix(GRAPH_AGGREGATE_PREFIX)
        for aggregate_id, position in rows
        if int(position) > 0 and aggregate_id.startswith(GRAPH_AGGREGATE_PREFIX)
    }


def activity_payload_for_mode(
    event_type: str,
    payload: dict[str, Any],
    payload_mode: ActivityPayloadMode,
) -> dict[str, Any]:
    if event_type == "command_rejected" or event_type.startswith("callback_rejected_"):
        payload = {**payload, "disposition": "rejected"}
    if payload_mode == "full":
        return payload
    if event_type == "agent_output":
        return _summarize_agent_output_payload(payload)
    if event_type == "graph_submission_gate_audited" and payload.get("phase") == "gate_ownership":
        report = payload.get("report")
        if isinstance(report, dict):
            typed_report = cast(dict[str, Any], report)
            payload = {
                **payload,
                "report": {key: value for key, value in typed_report.items() if key != "command"},
            }
    return {
        key: _compact_activity_value(key, value, depth=0)
        for key, value in payload.items()
        if key not in _HEAVY_ACTIVITY_PAYLOAD_KEYS
    } | {
        f"{key}_summary": _summarize_heavy_activity_value(value)
        for key, value in payload.items()
        if key in _HEAVY_ACTIVITY_PAYLOAD_KEYS
    }


def _summarize_agent_output_payload(payload: dict[str, Any]) -> dict[str, Any]:
    lines = payload.get("lines")
    typed_lines = [str(line) for line in cast(list[Any], lines)] if isinstance(lines, list) else []
    summary = {
        key: _compact_activity_value(key, value, depth=0)
        for key, value in payload.items()
        if key != "lines"
    }
    summary["line_count"] = len(typed_lines)
    summary["preview_lines"] = [
        _truncate_activity_string(line) for line in typed_lines[:AGENT_OUTPUT_PREVIEW_LINES]
    ]
    if len(typed_lines) > AGENT_OUTPUT_PREVIEW_LINES:
        summary["omitted_lines"] = len(typed_lines) - AGENT_OUTPUT_PREVIEW_LINES
    return summary


def _compact_activity_value(key: str, value: Any, *, depth: int) -> Any:
    if key in _HEAVY_ACTIVITY_PAYLOAD_KEYS:
        return _summarize_heavy_activity_value(value)
    if isinstance(value, str):
        return _truncate_activity_string(value)
    if isinstance(value, list):
        typed_value = cast(list[Any], value)
        if depth >= ACTIVITY_SUMMARY_MAX_DEPTH:
            return {"item_count": len(typed_value), "payload_mode": "summary"}
        compacted = [
            _compact_activity_value("", item, depth=depth + 1)
            for item in typed_value[:ACTIVITY_SUMMARY_MAX_LIST_ITEMS]
        ]
        if len(typed_value) > ACTIVITY_SUMMARY_MAX_LIST_ITEMS:
            compacted.append({"omitted_items": len(typed_value) - ACTIVITY_SUMMARY_MAX_LIST_ITEMS})
        return compacted
    if isinstance(value, dict):
        typed_value = cast(dict[Any, Any], value)
        if depth >= ACTIVITY_SUMMARY_MAX_DEPTH:
            return {"key_count": len(typed_value), "payload_mode": "summary"}
        return {
            str(child_key): _compact_activity_value(str(child_key), child_value, depth=depth + 1)
            for child_key, child_value in typed_value.items()
        }
    return value


def _summarize_heavy_activity_value(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        return {
            "char_count": len(value),
            "preview": _truncate_activity_string(value),
            "payload_mode": "summary",
        }
    if isinstance(value, list):
        return {"item_count": len(cast(list[Any], value)), "payload_mode": "summary"}
    if isinstance(value, dict):
        return {"key_count": len(cast(dict[Any, Any], value)), "payload_mode": "summary"}
    return {"present": value is not None, "payload_mode": "summary"}


def _truncate_activity_string(value: str) -> str:
    if len(value) <= ACTIVITY_SUMMARY_MAX_STRING_CHARS:
        return value
    return value[:ACTIVITY_SUMMARY_MAX_STRING_CHARS] + "... [truncated]"


def _run_to_response(
    run: Run,
    *,
    is_graph_backed: bool = False,
    graph_lifecycle: GraphRunLifecycleView,
    graph_pending_actions: list[dict[str, Any]] | None = None,
    graph_task_states: dict[str, str] | None = None,
    graph_node_states: dict[str, str] | None = None,
    graph_step_summary_available: bool = True,
    graph_task_progress: dict[str, GraphTaskProgressValue] | None = None,
    graph_unit_progress: dict[str, GraphTaskUnitProgressValue] | None = None,
) -> RunResponse:
    """Convert domain Run to API response."""
    # Parse routine config if available for gate information
    routine_config: RoutineConfig | None = None
    if run.routine_embedded is not None:
        try:
            routine_config = RoutineConfig.model_validate(run.routine_embedded)
        except ValidationError:
            # Stored routine may not match current validation rules
            # (e.g. stricter validators added after run was created).
            # Degrade gracefully — gate info won't be available.
            pass

    graph_step_summary_available = graph_step_summary_available and routine_config is not None
    if routine_config is not None:
        declared_regions = {
            task_region_id(step.id, task.id) for step in routine_config.steps for task in step.tasks
        }
        dynamic_regions = set(graph_task_states or {}) - declared_regions
        graph_step_summary_available = graph_step_summary_available and all(
            (progress := (graph_task_progress or {}).get(region)) is not None
            and progress.step_id is not None
            and progress.task_id is not None
            for region in dynamic_regions
        )
    steps = (
        graph_step_summaries(
            routine_config,
            task_states=graph_task_states or {},
            node_states=graph_node_states or {},
            pending_actions=graph_pending_actions or [],
            run_status=graph_lifecycle.status,
            task_progress=graph_task_progress,
            available_actions=list(graph_lifecycle.available_actions),
            unit_progress=graph_unit_progress,
        )
        if graph_step_summary_available
        else []
    )

    metrics = compute_run_metrics(run)
    token_usage_schemas = [token_usage_to_schema(u) for u in metrics.token_usage_by_model]

    from orchestrator.api.schemas.runs import EnvFileSpecSchema

    # Compute relative worktree path from CWD
    worktree_relative_path: str | None = None
    if run.worktree_path:
        try:
            worktree_relative_path = str(Path(run.worktree_path).relative_to(Path.cwd()))
        except ValueError:
            # worktree_path is not relative to cwd, use as-is
            worktree_relative_path = run.worktree_path

    available_actions = list(graph_lifecycle.available_actions)
    action_availability = {
        action: RunActionAvailability(
            available=True,
            required_inputs=(
                ["agent_runner"]
                if action == "resume"
                and (
                    run.agent_runner_type is None
                    or run.agent_runner_type == AgentRunnerType.RETIRED
                )
                and graph_lifecycle.status not in {"finalizing", "finalization_failed"}
                else []
            ),
        )
        for action in available_actions
    }

    return RunResponse(
        id=run.id,
        repo_name=run.repo_name,
        status=graph_lifecycle.status,
        pause_reason=graph_lifecycle.pause_reason,
        pause_kind=graph_lifecycle.pause_kind,
        resume_warnings=list(graph_lifecycle.resume_warnings),
        resume_confirmation_required=any(
            action.get("action_type") == "clarification" for action in graph_pending_actions or []
        ),
        available_actions=available_actions,
        action_availability=action_availability,
        pending_action_count=(
            len(graph_pending_actions) if graph_pending_actions is not None else None
        ),
        pending_action_step_id=(
            str(graph_pending_actions[0]["step_id"])
            if graph_pending_actions and graph_pending_actions[0].get("step_id")
            else None
        ),
        pending_action_task_id=(
            str(graph_pending_actions[0]["task_id"])
            if graph_pending_actions and graph_pending_actions[0].get("task_id")
            else None
        ),
        pending_action_type=(
            str(graph_pending_actions[0]["action_type"]) if graph_pending_actions else None
        ),
        is_graph_backed=is_graph_backed,
        last_error=graph_lifecycle.last_error,
        graph_step_summary_available=graph_step_summary_available,
        routine_id=run.routine_id,
        routine_sha=run.routine_sha,
        routine_source=run.routine_source.value if run.routine_source else None,
        routine_embedded=run.routine_embedded,
        routine_path=run.routine_path,
        routine_commit=run.routine_commit,
        parent_run_id=run.parent_run_id,
        parent_slice_id=run.parent_slice_id,
        oversight_state=run.oversight_state,
        agent_runner_type=run.agent_runner_type.value if run.agent_runner_type else None,
        agent_runner_type_display=get_agent_runner_display_name(
            run.agent_runner_type, run.agent_runner_config
        ),
        agent_icon=get_agent_runner_icon(run.agent_runner_type),
        agent_runner_config=run.agent_runner_config,
        verifier_model=run.verifier_model,
        worktree_enabled=run.worktree_enabled,
        worktree_path=run.worktree_path,
        worktree_relative_path=worktree_relative_path,
        source_branch=run.source_branch,
        source_branch_sha=run.source_branch_sha,
        intended_seed_sha=run.intended_seed_sha,
        merge_strategy=run.merge_strategy,
        config=run.config,
        env_file_specs=[
            EnvFileSpecSchema(path=spec.relative_path, promote_on_success=spec.promote_on_success)
            for spec in run.env_file_specs
        ],
        env_source_dir=run.env_source_dir,
        steps=steps,
        current_step_index=next(
            (index for index, step in enumerate(steps) if not step.completed), len(steps)
        ),
        created_at=run.created_at,
        updated_at=run.updated_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        agent_runner_started_at=run.agent_runner_started_at,
        total_tokens_read=metrics.total_tokens_read,
        total_tokens_write=metrics.total_tokens_write,
        total_tokens_cache=metrics.total_tokens_cache,
        total_duration_ms=metrics.total_duration_ms,
        total_num_actions=metrics.total_num_actions,
        token_usage_by_model=token_usage_schemas,
        estimated_cost_usd=metrics.estimated_cost_usd,
        cost_disclaimer=metrics.cost_disclaimer,
    )


async def _graph_run_to_response(
    run: Run,
    service: GraphRunLifecycleService,
    *,
    is_graph_backed: bool = False,
    actionable_actions: list[dict[str, Any]] | None = None,
    actions_read: bool = False,
) -> RunResponse:
    """Assemble graph status and UI-compatible steps from graph-owned facts."""
    view = await service.lifecycle_view(run.id)
    graph_step_summary_available = True
    try:
        task_states, node_states = await service.summary_states(run.id)
    except GraphReadModelUnavailable as exc:
        logger.debug("Graph step summary unavailable for run %s: %s", run.id, exc)
        task_states, node_states = {}, {}
        graph_step_summary_available = False
    return _run_to_response(
        run,
        is_graph_backed=is_graph_backed,
        graph_lifecycle=view,
        graph_pending_actions=(
            actionable_actions if actions_read else await service.read_actionable_actions(run.id)
        ),
        graph_task_states=task_states,
        graph_node_states=node_states,
        graph_task_progress=await service.task_progress(run.id)
        if graph_step_summary_available
        else {},
        graph_unit_progress=await service.task_unit_progress(run.id)
        if graph_step_summary_available
        else {},
        graph_step_summary_available=graph_step_summary_available,
    )


def _build_run_from_request(
    request: CreateRunRequest,
    routine_dirs: list[tuple[Path, RoutineSource]],
    config: GlobalConfig,
    *,
    repo_name: str | None = None,
    branch: str | None = None,
) -> tuple[Run, RoutineConfig]:
    """Build a draft run from a create request without persisting it."""
    resolved_repo_name = repo_name or request.repo_name
    resolved_branch = branch or request.branch

    if request.routine_embedded is not None:
        try:
            routine_config = RoutineConfig.model_validate(request.routine_embedded)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {"loc": e.get("loc", []), "msg": e.get("msg", ""), "type": e.get("type", "")}
                    for e in exc.errors()
                ],
            ) from exc
        run = create_run_from_routine(
            routine=routine_config,
            repo_name=resolved_repo_name,
            source_branch=resolved_branch,
            config=request.config if request.config else None,
            routine_source=RoutineSource.EMBEDDED,
        )
        run.routine_embedded = request.routine_embedded
    else:
        found = discover_routines(routine_dirs)
        routine_config = None
        matched_routine = None
        source = RoutineSource.LOCAL
        for routine in found:
            if routine.config.id == request.routine_id:
                routine_config = routine.config
                matched_routine = routine
                source = routine.source
                break

        if routine_config is None or matched_routine is None:
            raise RoutineNotFoundError(request.routine_id or "")

        if routine_config.graph and isinstance(matched_routine.path, Path):
            try:
                version = get_routine_version(matched_routine.path)
                if version.dirty or load_routine_from_path(matched_routine.path) != routine_config:
                    raise ValueError("commit the graph routine before launch")
                matched_routine.commit = version.sha
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error

        run = create_run_from_routine(
            routine=routine_config,
            repo_name=resolved_repo_name,
            source_branch=resolved_branch,
            config=request.config if request.config else None,
            routine_source=source,
            routine_path=str(matched_routine.path) if matched_routine.commit else None,
            routine_commit=matched_routine.commit,
            routine_sha=matched_routine.commit,
        )
        if isinstance(matched_routine.path, Path):
            run.routine_source_dir = str(matched_routine.path.parent)
        run.routine_embedded = routine_config.model_dump(mode="json", by_alias=True)

    if request.merge_strategy is not None:
        run.merge_strategy = request.merge_strategy

    if routine_config.graph:
        if request.env_files or request.reliable_plan_evaluation_reference:
            raise HTTPException(
                status_code=422, detail="programs require standard execution settings"
            )
        if request.routine_embedded is not None:
            raise HTTPException(status_code=422, detail="choose a committed program by routine_id")
        if not request.agent_runner_type or not is_graph_capable_configuration(
            request.agent_runner_type, request.agent_runner_config
        ):
            raise HTTPException(status_code=422, detail="select a graph-capable runner")
        try:
            freeze_program(run, routine_config, config, request.config)
        except ValueError as error:
            key = str(error).split(":")[0]
            raise HTTPException(
                status_code=422,
                detail=[{"loc": ["body", "config", key], "msg": str(error), "type": "value_error"}],
            ) from error

    try:
        if not routine_config.graph:
            validate_graph_routine(
                routine_config,
                task_units=run.config.get("task_units") is True,
            )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if request.agent_runner_type is not None:
        run.agent_runner_type = request.agent_runner_type

    if request.agent_runner_config:
        if run.agent_runner_type is not None:
            from orchestrator.runners import AGENT_CONFIG_FIELDS

            valid_fields = AGENT_CONFIG_FIELDS.get(run.agent_runner_type, set())
            unknown = set(request.agent_runner_config.keys()) - valid_fields
            if unknown:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Unknown agent_runner_config fields for {run.agent_runner_type.value}: "
                        f"{sorted(unknown)}. Valid fields: {sorted(valid_fields)}"
                    ),
                )
            if run.agent_runner_type == AgentRunnerType.CODEX_SERVER:
                local_provider = request.agent_runner_config.get("local_provider")
                if local_provider is not None and (
                    not isinstance(local_provider, str)
                    or local_provider not in {"openai", "lmstudio"}
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="local_provider must be one of: openai, lmstudio",
                    )
        run.agent_runner_config = request.agent_runner_config
        run.verifier_model = request.agent_runner_config.get("model")

    if request.env_files and request.env_files.files is not None:
        request_specs = [f.model_dump() for f in request.env_files.files]
    else:
        request_specs = None

    env_specs = resolve_env_specs(
        routine_specs=routine_config.env_files if routine_config.env_files else None,
        request_specs=request_specs,
    )
    run.env_file_specs = env_specs
    if request.env_files and request.env_files.source_dir:
        run.env_source_dir = request.env_files.source_dir

    return run, routine_config


async def _prepare_program_assignments(
    session: AsyncSession,
    run: Run,
    routine: RoutineConfig,
    codex_models_fn: Callable[[], list[str]],
) -> None:
    if not routine.graph:
        return
    if "model" in run.agent_runner_config and not isinstance(run.agent_runner_config["model"], str):
        raise HTTPException(status_code=422, detail="model must be a string")
    await seed_default_agents(session)
    try:
        assignments = await program_assignments(session, run, routine)
    except (AgentNotFoundError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    models = {v["model"] for v in assignments.values() if v["model"]}
    if (
        models
        and run.agent_runner_type
        and _is_codex_runner(run.agent_runner_type, run.agent_runner_config)
        and not _uses_lmstudio_codex(run.agent_runner_config)
    ):
        available = await asyncio.to_thread(codex_models_fn)
        for model in models:
            if error_message := validate_codex_model_selection(model, available):
                raise HTTPException(status_code=422, detail=error_message)
    run.config["_program_assignments"] = assignments
    try:
        validate_graph_routine(
            routine, task_units=run.config.get("task_units") is True, run_config=run.config
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post(
    "/reliable-plan-qualification",
    response_model=ReliablePlanQualificationGrant | CodingGrant,
    status_code=201,
)
async def create_reliable_plan_qualification(
    session: Annotated[AsyncSession, Depends(get_session)],
    qualifier: Annotated[ReliablePlanQualifier, Depends(get_reliable_plan_qualifier)],
    codex_models_fn: Annotated[Callable[[], list[str]], Depends(get_codex_models_fn)],
    routine_dirs: Annotated[list[tuple[Path, RoutineSource]], Depends(get_routine_dirs)],
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    request: ReliablePlanQualificationRequest | None = None,
) -> ReliablePlanQualificationGrant | CodingGrant:
    """Run the selected canonical scenarios and issue a single-use server grant."""
    interaction_contract = request.interaction_contract if request else "legacy"
    if interaction_contract == "coding-v1":
        if not request or not request.launch:
            raise HTTPException(status_code=422, detail="expected coding launch")
        run, routine = await asyncio.to_thread(
            _build_run_from_request, request.launch, routine_dirs, config
        )
        if not isinstance(routine.graph, CodingProgram) or not run.intended_seed_sha:
            raise HTTPException(status_code=422, detail="expected committed coding-v1 program")
        if request.launch.reliable_plan_qualification_reference:
            raise HTTPException(
                status_code=422, detail="qualification launch must omit a prior grant"
            )
        await _prepare_program_assignments(session, run, routine, codex_models_fn)
        grant_v1 = CodingGrant.model_validate(
            {"reference": "rpq_" + secrets.token_urlsafe(32), **launch_identity(run)}
        )
        await ReliablePlanQualificationRepository(session).issue(
            grant_v1.reference, launch_identity(run)
        )
        await commit_with_event_outbox(session)
        return grant_v1
    manifest = canonical_reliable_plan_scenario_manifest(interaction_contract=interaction_contract)
    with TemporaryDirectory(prefix="orchestrator-reliable-plan-") as temp_dir:
        qualification_run = await qualifier(
            manifest,
            root=Path(temp_dir).resolve(),
        )
    grant = await issue_reliable_plan_qualification(
        session,
        manifest,
        qualification_run.projection,
        qualification_run.accepted_receipt_record_id,
        reference_factory=lambda: secrets.token_urlsafe(32),
    )
    await commit_with_event_outbox(session)
    return grant


@router.post("", response_model=RunResponse, status_code=201)
async def create_run(
    request: CreateRunRequest,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    routine_dirs: Annotated[list[tuple[Path, RoutineSource]], Depends(get_routine_dirs)],
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    codex_models_fn: Annotated[Callable[[], list[str]], Depends(get_codex_models_fn)],
    evaluation_clock: Annotated[Callable[[], datetime], Depends(get_evaluation_clock)],
) -> RunResponse:
    """Create a new run from a routine (by ID or embedded inline)."""
    if (
        has_caller_supplied_reliable_plan_authorization(request.config)
        or EVALUATION_AUTHORIZATION_KEY in request.config
    ):
        raise HTTPException(
            status_code=422,
            detail="reliable-plan authorization is server-owned",
        )
    run, routine = await asyncio.to_thread(_build_run_from_request, request, routine_dirs, config)
    await _prepare_program_assignments(session, run, routine, codex_models_fn)
    skeleton_id = run.config.get("reliable_plan_skeleton_id")
    reference = request.reliable_plan_qualification_reference
    if isinstance(routine.graph, CodingProgram):
        if not reference or request.reliable_plan_evaluation_reference or request.env_files:
            raise HTTPException(
                status_code=422,
                detail="coding-v1 requires a matching launch grant and standard environment",
            )
        try:
            receipt = await ReliablePlanQualificationRepository(session).consume(reference, run.id)
        except ReliablePlanQualificationReferenceError as error:
            raise HTTPException(
                status_code=409 if error.cause == "consumed" else 422, detail=str(error)
            ) from error
        if receipt != launch_identity(run):
            raise HTTPException(
                status_code=422,
                detail="coding-v1 grant differs from source, definition, runner or settings",
            )
        run.config["_coding_grant"] = reference
    elif skeleton_id is not None:
        if skeleton_id != RELIABLE_PLAN_SCENARIO_ID:
            raise HTTPException(status_code=422, detail="unknown reliable-plan skeleton_id")
        if reference is None:
            raise HTTPException(
                status_code=422,
                detail="reliable-plan skeleton requires a qualification reference",
            )
        try:
            assignments = ReliablePlanEvaluationArm.model_validate(
                run.config.get("reliable_plan_model_assignments")
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail="invalid reliable-plan model assignments",
            ) from exc
        run.config = {
            **run.config,
            "reliable_plan_model_assignments": assignments.model_dump(mode="json"),
        }
        if run.agent_runner_type is None:
            raise HTTPException(
                status_code=422,
                detail="reliable-plan skeleton requires a selected runner",
            )
        try:
            reliable_plan_assignment_carrier(
                skeleton_id=skeleton_id,
                arm=assignments,
                selected_runner_type=run.agent_runner_type.value,
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail="reliable-plan assignments must match the selected runner",
            ) from exc
        try:
            facts = await consume_reliable_plan_qualification(
                session,
                reference=reference,
                run_id=run.id,
                skeleton_id=skeleton_id,
            )
        except ReliablePlanQualificationReferenceError as exc:
            status_code = {"consumed": 409, "unknown": 422, "unbound": 422}[exc.cause]
            raise HTTPException(status_code=status_code, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        run.config = {
            **run.config,
            "_reliable_plan_authorization": sealed_reliable_plan_run_authorization(
                reference,
                facts,
            ),
        }
    elif reference is not None:
        raise HTTPException(
            status_code=422,
            detail="qualification reference requires a reliable-plan skeleton",
        )

    if request.reliable_plan_evaluation_reference is not None:
        try:
            binding = await consume_evaluation_case(
                session,
                reference=request.reliable_plan_evaluation_reference,
                run_id=run.id,
                repo_name=run.repo_name,
                branch=run.source_branch,
                routine=run.routine_embedded,
                config=run.config,
                runner_type=run.agent_runner_type.value if run.agent_runner_type else None,
                now=evaluation_clock(),
            )
        except (
            EvaluationAdmissionError,
            ReliablePlanQualificationReferenceError,
            ValidationError,
        ) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if run.agent_runner_config or run.env_file_specs or not run.worktree_enabled:
            raise HTTPException(
                status_code=422, detail="evaluation runner and environment are frozen"
            )
        run.config = {**run.config, EVALUATION_AUTHORIZATION_KEY: binding}

    # Validate Codex model selection before persisting the run.
    if not routine.graph and run.agent_runner_type is not None and run.agent_runner_config:
        model = run.agent_runner_config.get("model")
        if (
            model
            and isinstance(model, str)
            and _is_codex_runner(run.agent_runner_type, run.agent_runner_config)
            and not _uses_lmstudio_codex(run.agent_runner_config)
        ):
            available = await asyncio.to_thread(codex_models_fn)
            err = validate_codex_model_selection(model, available)
            if err:
                raise HTTPException(status_code=422, detail=err)

    created = await service.create_run(run)
    return await _graph_run_to_response(created, graph_service)


@router.get("", response_model=RunListResponse)
async def list_runs(
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    repo_name: str | None = Query(default=None),
    status: str | None = Query(default=None),
    recent_hours: int | None = Query(default=None, ge=1),
    limit: int | None = Query(default=None, ge=1, description="Maximum number of runs to return"),
) -> RunListResponse:
    """List runs with optional filters.

    When no filters are specified, returns the most recent runs up to
    dashboard.max_recent_runs from global config (unless overridden by limit parameter).
    """
    if status is not None:
        valid_statuses = [e.value for e in RunStatus] + [
            "finalizing",
            "finalization_failed",
            "blocked",
        ]
        if status not in valid_statuses:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid status '{status}'. Valid options: {', '.join(valid_statuses)}",
            )
    if recent_hours is not None:
        runs = await service.list_runs_recent(recent_hours)
    elif repo_name is not None:
        runs = await service.list_runs_by_repo(repo_name)
    elif status is not None:
        runs = await service.list_runs()
    else:
        # Apply max_recent_runs from config when no other filters are specified
        effective_limit = limit if limit is not None else config.dashboard.max_recent_runs
        runs = await service.list_runs(limit=effective_limit)

    graph_backed = await _graph_backed_run_ids(session, [r.id for r in runs])
    graph_snapshots = await graph_service.routine_snapshots([run.id for run in runs])
    responses: list[RunResponse] = []
    for run in runs:
        graph_run = run.model_copy(update={"routine_embedded": graph_snapshots.get(run.id)})
        graph_response = await _graph_run_to_response(
            graph_run, graph_service, is_graph_backed=run.id in graph_backed
        )
        responses.append(graph_response.model_copy(update={"routine_embedded": None}))
    if status is not None:
        responses = [run for run in responses if run.status == status]
    return RunListResponse(runs=responses)


@router.get("/fleet", response_model=FleetRunListResponse)
async def list_fleet_runs(
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    routine_dirs: Annotated[list[tuple[Path, RoutineSource]], Depends(get_routine_dirs)],
    search: str | None = Query(default=None, max_length=256),
    status: Literal[
        "draft",
        "active",
        "stopping",
        "paused",
        "cancelled",
        "failed",
        "completed",
        "finalizing",
        "finalization_failed",
        "blocked",
    ]
    | None = None,
    repo_name: str | None = Query(default=None, max_length=256),
    recent_hours: int | None = Query(default=None, ge=1),
    needs_input: bool = False,
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> FleetRunListResponse:
    """Scan operational history in bounded batches using canonical readback."""
    now = datetime.now(timezone.utc)
    store = GraphEventStore(session)
    last_key: tuple[datetime, str] | None = None
    total = 0
    fleet_count = 0
    running = 0
    status_complete = True
    unknown_attention = 0
    selected: list[RunResponse] = []
    needle = search.strip().casefold() if search else ""
    routine_names = (
        {
            item.config.id: item.config.name
            for item in await asyncio.to_thread(discover_routines, routine_dirs)
        }
        if needle
        else {}
    )
    while True:
        query = (
            select(RunModel.id, RunModel.updated_at)
            .order_by(RunModel.updated_at.desc(), RunModel.id.desc())
            .limit(100)
        )
        if last_key is not None:
            last_time, last_id = last_key
            query = query.where(
                or_(
                    RunModel.updated_at < last_time,
                    and_(RunModel.updated_at == last_time, RunModel.id < last_id),
                )
            )
        rows = (await session.execute(query)).all()
        if not rows:
            break
        last_key = (rows[-1].updated_at, rows[-1].id)
        for run_id, _updated_at in rows:
            run = await graph_service.get_run(run_id)
            fleet_count += 1
            try:
                view = await graph_service.lifecycle_view(run_id)
                public_status = view.status
                running += int(public_status == "active")
            except GraphReadModelUnavailable:
                status_complete = False
                public_status = "unknown"
                view = GraphRunLifecycleView(run_state=None, status="blocked")
            if repo_name is not None and repo_name.casefold() not in run.repo_name.casefold():
                continue
            updated = run.updated_at
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if recent_hours is not None and updated < now - timedelta(hours=recent_hours):
                continue
            routine = run.routine_embedded or {}
            routine_name = routine_names.get(run.routine_id or "") or routine.get("name", "")
            if needle and not any(
                needle in str(value or "").casefold()
                for value in (run.id, run.repo_name, run.routine_id, routine_name, public_status)
            ):
                continue
            if status is not None and public_status != status:
                continue
            actions = await graph_service.read_actionable_actions(run_id)
            if actions is None:
                unknown_attention += 1
            if needs_input and not actions:
                continue
            total += 1
            if offset <= total - 1 < offset + limit:
                try:
                    task_states, node_states = await graph_service.summary_states(run_id)
                    progress = await graph_service.task_progress(run_id)
                    unit_progress = await graph_service.task_unit_progress(run_id)
                    summaries_available = True
                except GraphReadModelUnavailable:
                    task_states, node_states, progress, unit_progress = {}, {}, {}, {}
                    summaries_available = False
                response = _run_to_response(
                    run,
                    is_graph_backed=await store.current_position(run_id) > 0,
                    graph_lifecycle=view,
                    graph_pending_actions=actions,
                    graph_task_states=task_states,
                    graph_node_states=node_states,
                    graph_task_progress=progress,
                    graph_unit_progress=unit_progress,
                    graph_step_summary_available=summaries_available,
                ).model_copy(update={"routine_embedded": None, "status": public_status})
                selected.append(response)
    return FleetRunListResponse(
        runs=selected,
        total_count=total,
        running_count=running if status_complete else None,
        fleet_count=fleet_count,
        unknown_attention_count=unknown_attention,
        attention_complete=unknown_attention == 0,
        status_complete=status_complete,
        limit=limit,
        offset=offset,
        has_more=offset + len(selected) < total,
        generated_at=now,
    )


@router.get("/{run_id}/trace", response_model=RunTraceResponse)
async def get_run_trace(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    limit: int = Query(default=50, ge=1, le=100),
    before: int | None = Query(default=None, ge=1),
) -> RunTraceResponse:
    """Read a bounded page of canonical graph runner executions, newest first."""
    run = await graph_service.get_run(run_id)
    await graph_service.lifecycle_view(run_id)
    page = await read_graph_execution_history(session, run_id, limit=limit, before=before)
    labels = graph_run_labels(run.routine_embedded)
    executions: list[RunTraceExecution] = []
    for entry in page.executions:
        task_title, step_title = labels.titles(entry.model_dump())
        executions.append(
            RunTraceExecution(**entry.model_dump(), task_title=task_title, step_title=step_title)
        )
    return RunTraceResponse(
        run_id=run_id,
        availability="available",
        graph_position=page.graph_position,
        executions=executions,
        has_more=page.has_more,
        next_before=page.next_before,
    )


@router.get("/{run_id}", response_model=RunResponse)
async def get_run(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    graph_store: Annotated[Any, Depends(get_graph_store)],
) -> RunResponse:
    """Get a run by ID."""
    run = await graph_service.get_run(run_id)
    graph_position = await graph_store.current_position(run_id)
    return await _graph_run_to_response(run, graph_service, is_graph_backed=graph_position > 0)


async def _pending_control_signal_facts(
    session: AsyncSession,
    run_id: str,
    *,
    limit: int = 20,
) -> tuple[list[dict[str, Any]], bool]:
    """Read a bounded window of unprocessed durable signal intents."""
    processed = aliased(EventV2Model)
    is_unprocessed = not_(
        exists(
            select(1).where(
                processed.aggregate_id == EventV2Model.aggregate_id,
                processed.event_type == "signal_processed",
                func.json_extract(processed.payload, "$.enqueued_position") == EventV2Model.version,
            )
        )
    )
    base_filter = (
        EventV2Model.aggregate_id == run_id,
        EventV2Model.event_type == "signal_enqueued",
        is_unprocessed,
    )
    rows = list(
        (
            await session.execute(
                select(EventV2Model.position, EventV2Model.payload, EventV2Model.timestamp)
                .where(*base_filter)
                .order_by(EventV2Model.version)
                .limit(limit + 1)
            )
        ).all()
    )
    facts: list[dict[str, Any]] = []
    for signal_id, serialized_payload, created_at in rows[:limit]:
        payload = json.loads(serialized_payload)
        signal_type = payload.get("signal_type")
        if isinstance(signal_type, str):
            facts.append(
                {
                    "signal_id": signal_id,
                    "signal_type": signal_type,
                    "created_at": created_at,
                }
            )
    return facts, len(rows) > limit


@router.get("/{run_id}/evidence-digest", response_model=RunEvidenceDigestResponse)
async def get_run_evidence_digest(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    graph_store: Annotated[Any, Depends(get_graph_store)],
    session: Annotated[AsyncSession, Depends(get_session)],
    max_nodes: int = Query(default=3, ge=1, le=10),
    include_node_evidence: bool = Query(default=True),
    pending_actions_offset: int = Query(default=0, ge=0),
) -> RunEvidenceDigestResponse:
    """Return a bounded digest for benchmarking and run-detail readback."""
    run = await graph_service.get_run(run_id)
    # This endpoint is deliberately a read-model consumer: never read or
    # decode a checkpoint, and never replay a run's event history here.
    graph_position = await graph_store.current_position(run_id)
    graph_health = await graph_store.read_bounded_graph_health(run_id, detail_limit=1)
    digest_read_model = await graph_store.read_evidence_digest_read_model(
        run_id,
        max_nodes=max_nodes,
    )
    evidence_by_node: dict[str, tuple[EventEnvelope, ...]] | None = None
    associated_lease_ids_by_node: dict[str, frozenset[str]] | None = None
    partial_evidence_node_ids: frozenset[str] = frozenset()
    selected_node_ids = tuple(node.node_id for node in digest_read_model.node_summaries)
    if selected_node_ids:
        bounded_evidence = await graph_store.read_bounded_node_evidence(
            run_id,
            selected_node_ids,
        )
        evidence_by_node = bounded_evidence.events_by_node
        associated_lease_ids_by_node = bounded_evidence.lease_ids_by_node
        partial_evidence_node_ids = bounded_evidence.truncated_node_ids
    pending_actions = await graph_service.read_actionable_actions(run_id)
    pending_signal_limit = 20
    pending_signals, pending_signals_truncated = await _pending_control_signal_facts(
        session, run_id, limit=pending_signal_limit
    )
    selected_runner = run.agent_runner_type
    runner_capability_status: Literal["supported", "unsupported", "unavailable"] = (
        "unavailable"
        if selected_runner is None or selected_runner is AgentRunnerType.RETIRED
        else "supported"
        if is_graph_capable_configuration(selected_runner, run.agent_runner_config)
        else "unsupported"
    )
    detail = await _graph_run_to_response(
        run,
        graph_service,
        is_graph_backed=graph_position > 0,
        actionable_actions=pending_actions,
        actions_read=True,
    )
    return build_run_evidence_digest_response(
        run,
        [],
        pending_actions=pending_actions,
        pending_actions_offset=pending_actions_offset,
        graph_steps=detail.steps if detail.graph_step_summary_available else None,
        max_nodes=max_nodes,
        include_node_evidence=include_node_evidence,
        graph_event_count=graph_position,
        evidence_by_node=evidence_by_node,
        associated_lease_ids_by_node=associated_lease_ids_by_node,
        partial_evidence_node_ids=partial_evidence_node_ids,
        projection_available=False,
        read_model_nodes=tuple(
            {
                "node_id": node.node_id,
                "state": node.state,
                "role": node.role,
                "deferred_reason": node.deferred_reason,
            }
            for node in digest_read_model.node_summaries
        ),
        read_model_scheduler=(
            digest_read_model.ready_count,
            digest_read_model.blocked_count,
            digest_read_model.waiting_resource_count,
            digest_read_model.waiting_gate_count,
            digest_read_model.active_lease_count,
            digest_read_model.suspended_lease_count,
        ),
        read_model_blockers=digest_read_model.blockers,
        graph_position=graph_position,
        graph_state=graph_health.run_state,
        runner_capability_status=runner_capability_status,
        pending_control_signals=pending_signals,
        pending_control_signals_truncated=pending_signals_truncated,
        effort_accounting=(
            await graph_store.run_effort_accounting(run_id) if graph_position > 0 else None
        ),
        graph_lifecycle=await read_graph_lifecycle_view(session, run_id),
    )


@router.post("/{run_id}/start", response_model=RunResponse, status_code=202)
async def start_run(
    run_id: str,
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    evaluation_clock: Annotated[Callable[[], datetime], Depends(get_evaluation_clock)],
) -> RunResponse:
    """Start a run (DRAFT -> ACTIVE).

    Enqueues a RUN_START signal and returns 202 Accepted.
    The signal consumer will apply the DRAFT→ACTIVE transition asynchronously.
    """
    logger.info(f"API: Enqueueing RUN_START for run {run_id}")
    draft = await graph_service.get_run(run_id)
    if (draft.routine_embedded or {}).get("graph"):
        definition = RoutineConfig.model_validate(draft.routine_embedded)
        program = definition.graph
        try:
            commands = program.bind_commands(config.program_commands) if program else None
            if commands is None or commands != draft.config.get("_program_commands"):
                raise ValueError("program command permissions changed since creation")
            await asyncio.to_thread(require_executables, commands)
            if await program_assignments(session, draft, definition) != draft.config.get(
                "_program_assignments"
            ):
                raise ValueError("agent or profile settings changed since creation")
            if isinstance(program, CodingProgram):
                receipt = await ReliablePlanQualificationRepository(session).require_bound(
                    str(draft.config.get("_coding_grant")), run_id
                )
                if receipt != launch_identity(draft):
                    raise ValueError("saved launch differs from qualification grant")
        except (ValueError, AgentNotFoundError, ReliablePlanQualificationReferenceError) as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    try:
        await validate_bound_evaluation_run(session, run_id=run_id, now=evaluation_clock())
    except EvaluationAdmissionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    run = await graph_service.start_run(run_id)
    return await _graph_run_to_response(run, graph_service)


@router.post("/{run_id}/cancel", response_model=RunResponse, status_code=202)
async def cancel_run(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    graph_store: Annotated[Any, Depends(get_graph_store)],
) -> RunResponse:
    """Cancel a run (ACTIVE/PAUSED -> CANCELLED).

    Enqueues a CANCEL signal and returns 202 Accepted.
    """
    run = await graph_service.cancel_run(run_id)
    graph_position = await graph_store.current_position(run_id)
    return await _graph_run_to_response(run, graph_service, is_graph_backed=graph_position > 0)


@router.post("/{run_id}/pause", response_model=RunResponse, status_code=202)
async def pause_run(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    request: PauseRunRequest | None = None,
) -> RunResponse:
    """Pause a run (ACTIVE -> PAUSED).

    Enqueues a PAUSE signal and returns 202 Accepted.
    """
    reason = request.reason if request is not None else "manual_pause"
    error_detail = request.error_detail if request is not None else None
    run = await graph_service.pause_run(run_id, reason=reason, error_detail=error_detail)
    view = await read_graph_lifecycle_view(session, run_id)
    return await _graph_run_to_response(
        run, graph_service, is_graph_backed=view.run_state is not None
    )


@router.post("/{run_id}/resume", response_model=RunResponse, status_code=202)
async def resume_run(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    evaluation_clock: Annotated[Callable[[], datetime], Depends(get_evaluation_clock)],
    request: ResumeRunRequest | None = None,
) -> RunResponse:
    """Resume a run (PAUSED -> ACTIVE), optionally changing the agent.

    Enqueues a RESUME signal and returns 202 Accepted.
    Returns 409 if the run is in STOPPING state.
    """
    if await GraphConflictResolutionJobs(session_factory).has_active(run_id):
        raise HTTPException(status_code=409, detail="Conflict-resolution agent owns this worktree")
    try:
        await validate_bound_evaluation_run(session, run_id=run_id, now=evaluation_clock())
    except EvaluationAdmissionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    agent_runner_type = request.agent_runner_type if request else None
    agent_runner_config = request.agent_runner_config if request else None
    resume_strategy = request.resume_strategy if request else None

    try:
        run = await graph_service.resume_run(
            run_id,
            agent_runner_type=agent_runner_type,
            agent_runner_config=agent_runner_config,
            resume_strategy=resume_strategy,
            operator_request_id=str(uuid4()),
            confirm_skip_clarifications=request.confirm_skip_clarifications if request else False,
        )
    except GraphResumeConfirmationRequiredError as error:
        raise HTTPException(
            status_code=409, detail={"confirmation_required": True, "warning": str(error)}
        ) from error
    view = await read_graph_lifecycle_view(session, run_id)
    return await _graph_run_to_response(
        run, graph_service, is_graph_backed=view.run_state is not None
    )


@router.delete("/{run_id}", status_code=204)
async def delete_run(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    maintenance_mode: Annotated[bool, Depends(get_maintenance_mode)],
    discard: bool = Query(default=False),
) -> None:
    """Delete a run; discard requires an execution-disabled maintenance server."""
    if discard:
        if not maintenance_mode:
            raise HTTPException(status_code=409, detail="Discard requires serve --maintenance")
        await service.discard_run(run_id)
        return
    # Fetch run to check status
    await service.get_run(run_id)

    # Reject deletion if run is ACTIVE or PAUSED
    public_status = (await read_graph_lifecycle_view(session, run_id)).status
    if public_status in {
        "active",
        "stopping",
        "paused",
        "finalizing",
        "finalization_failed",
        "blocked",
    }:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete run with status {public_status}. Cancel or complete the run first.",
        )

    await service.delete_run(run_id)


@router.get("/{run_id}/activity", response_model=ActivityResponse)
async def get_activity(
    run_id: str,
    service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    event_store: Annotated[SqliteEventStore, Depends(get_event_store_v2)],
    after: int | None = Query(default=None),
    limit: int = Query(default=DEFAULT_ACTIVITY_LIMIT, ge=1, le=MAX_ACTIVITY_LIMIT),
    event_type: str | None = Query(default=None),
    payload_mode: ActivityPayloadMode = Query(default="summary"),
) -> ActivityResponse:
    """Get the activity log for a run.

    Returns a paginated, optionally filtered list of events enriched with
    step/task titles resolved from the current run state. Payloads are compact
    by default; pass ``payload_mode=full`` for transcript-style fields.
    """
    # Validate run exists (raises RunNotFoundError → 404)
    run = await service.get_run(run_id)

    labels = graph_run_labels(run.routine_embedded)

    # Fetch limit+1 to determine has_more
    rows = await event_store.get_events_paginated(
        run_id,
        after=after,
        limit=limit + 1,
        event_type=event_type,
    )

    has_more = len(rows) > limit
    rows = rows[:limit]

    events: list[ActivityEvent] = []
    for row in rows:
        payload = activity_payload_for_mode(row["event_type"], row["payload"], payload_mode)
        task_title, step_title = labels.titles(payload)

        events.append(
            ActivityEvent(
                id=row["id"],
                event_type=row["event_type"],
                timestamp=row["timestamp"],
                payload=payload,
                task_title=task_title,
                step_title=step_title,
            )
        )

    return ActivityResponse(run_id=run_id, events=events, has_more=has_more)


@router.get("/{run_id}/activity/stream")
async def stream_activity(
    run_id: str,
    service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    since_id: int | None = Query(default=None, description="Resume from this event ID (exclusive)"),
    event_type: str | None = Query(default=None, description="Filter by event type"),
    payload_mode: ActivityPayloadMode = Query(default="summary"),
    once: bool = Query(
        default=False, description="Yield all existing events and stop (for testing)"
    ),
) -> StreamingResponse:
    """Stream activity events as Server-Sent Events (SSE).

    Clients can reconnect with since_id to resume from the last received event.
    Events are sent in SSE format:

        data: {"id": 123, "event_type": "task_started", "timestamp": "...", ...}

    Args:
        run_id: The run to stream events for
        since_id: Resume streaming from events after this ID (for reconnection)
        event_type: Optional filter to only stream specific event types
        once: If true, yield all existing events and stop (useful for testing with ASGI transport)
    """
    # Validate run exists BEFORE returning StreamingResponse (raises RunNotFoundError → 404)
    run = await service.get_run(run_id)

    async def event_generator():
        """Generate SSE-formatted events."""
        labels = graph_run_labels(run.routine_embedded)

        last_id = since_id
        poll_interval = 0.5  # Poll every 500ms for new events

        try:
            while True:
                # Shield the DB session from anyio cancel scopes (triggered on
                # client disconnect by Starlette's StreamingResponse).  Without
                # the shield, a CancelledError propagating through the session's
                # __aexit__ leaves the connection in an invalid state, causing
                # SQLAlchemy's pool to call terminate() while the cancel scope
                # is still active – resulting in a noisy ERROR log and a
                # connection leak.  The shield lets the session close cleanly;
                # the pending cancellation is then delivered at the next
                # unshielded checkpoint (yield / asyncio.sleep below).
                rows: list[Any] = []
                with anyio.CancelScope(shield=True):
                    async with session_factory() as session:
                        store = create_wired_event_store_v2(session)
                        rows = await store.get_events_paginated(
                            run_id,
                            after=last_id,
                            limit=100,
                            event_type=event_type,
                        )

                # Stream each event as SSE (outside the session context)
                if rows:
                    for row in rows:
                        payload = activity_payload_for_mode(
                            row["event_type"], row["payload"], payload_mode
                        )
                        task_title, step_title = labels.titles(payload)

                        event = ActivityEvent(
                            id=row["id"],
                            event_type=row["event_type"],
                            timestamp=row["timestamp"],
                            payload=payload,
                            task_title=task_title,
                            step_title=step_title,
                        )

                        # Format as SSE (note: double newline ends the event)
                        event_json = event.model_dump_json()
                        # StreamingResponse needs bytes, not str
                        yield f"data: {event_json}\n\n".encode("utf-8")

                        last_id = row["id"]

                # If once=true, stop after first poll
                if once:
                    break

                # Wait before polling again
                await asyncio.sleep(poll_interval)

        except asyncio.CancelledError:
            # Client disconnected - clean up gracefully
            pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


@router.get("/{run_id}/branch-status", response_model=BranchStatusResponse)
async def get_branch_status_endpoint(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> BranchStatusResponse:
    """Get branch status for a run (ahead/behind counts, merge-ability).

    Requires: run has worktree_path and source_branch set.
    """
    from orchestrator.git import get_branch_status

    run = await service.get_run(run_id)

    if not run.worktree_path or not run.source_branch:
        raise HTTPException(
            status_code=400,
            detail="Run does not have a worktree or source branch configured",
        )

    # Derive the run branch name from the worktree convention
    run_branch = f"orchestrator/run-{run.id}"

    # Use the worktree path if it still exists, otherwise fall back to the main repo
    worktree_path = Path(run.worktree_path)
    repo_path = (
        worktree_path if worktree_path.exists() else config.paths.get_repos_path() / run.repo_name
    )

    status = await asyncio.to_thread(get_branch_status, repo_path, run_branch, run.source_branch)
    merge_disposition = await _get_merge_disposition(session, run=run, status=status)
    receipt = (
        await _merge_receipt_payload(
            session,
            run.id,
            event_type="run_worktree_commit_completed",
            commit_type="graph_run_finalization",
        )
        or {}
    )

    # Compute merge readiness snapshot
    blocking_reasons: list[str] = []
    if status.has_conflicts:
        readiness_status = "conflicts"
        blocking_reasons.append(
            f"merge conflicts predicted in {status.predicted_conflict_count} file(s)"
        )
    elif status.behind_count > 0:
        readiness_status = "behind"
        blocking_reasons.append(f"branch is {status.behind_count} commit(s) behind source")
    else:
        readiness_status = "ready"

    return BranchStatusResponse(
        final_commit=receipt.get("head_after") or receipt.get("commit_sha"),
        accepted_tree=receipt.get("accepted_tree_sha"),
        behind_count=status.behind_count,
        ahead_count=status.ahead_count,
        can_merge_cleanly=status.can_merge_cleanly,
        has_conflicts=status.has_conflicts,
        source_branch=run.source_branch,
        run_branch=run_branch,
        predicted_conflict_count=status.predicted_conflict_count,
        merge_readiness=MergeReadinessSnapshot(
            status=readiness_status,
            blocking_reasons=blocking_reasons,
        ),
        merge_disposition=merge_disposition,
    )


@router.post("/{run_id}/back-merge", response_model=BackMergeResponse)
async def back_merge_endpoint(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> BackMergeResponse:
    """Pull source branch changes into run branch.

    Allowed when a graph run is PAUSED.
    """
    from orchestrator.git import BackMergeResult, back_merge

    if await GraphConflictResolutionJobs(session_factory).has_active(run_id):
        raise HTTPException(status_code=409, detail="Conflict-resolution agent owns this worktree")
    run = await graph_service.get_run(run_id)
    public_status = (await read_graph_lifecycle_view(session, run_id)).status
    if public_status != "paused":
        raise HTTPException(
            status_code=409,
            detail=f"Back-merge is unavailable for run status {public_status}",
        )

    if not run.worktree_path or not run.source_branch:
        raise HTTPException(
            status_code=400,
            detail="Run does not have a worktree or source branch configured",
        )

    result = back_merge(Path(run.worktree_path), run.source_branch, abort_on_conflict=False)
    assert isinstance(result, BackMergeResult)

    if result.status == "clean":
        return BackMergeResponse(
            status="clean",
            merge_commit_sha=result.merge_commit_sha,
            conflict_files=[],
            conflict_count=0,
            merge_commit=result.merge_commit_sha,
            message=f"Merged {run.source_branch} into run branch",
        )
    # Conflicts — merge is left in-progress for the caller to resolve
    return BackMergeResponse(
        status="conflicts",
        merge_commit_sha=None,
        conflict_files=result.conflict_files,
        conflict_count=result.conflict_count,
        merge_commit=None,
        message=f"Merge conflicts detected with {run.source_branch}",
    )


@router.post("/{run_id}/merge-back", response_model=MergeBackResponse)
async def merge_back_endpoint(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    graph_store: Annotated[GraphEventStore, Depends(get_graph_store)],
    test_runner: Annotated[TestRunner, Depends(get_test_runner)],
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
    session: Annotated[AsyncSession, Depends(get_session)],
    emitter: Annotated[PersistentEventEmitter, Depends(get_event_emitter)],
    request: MergeBackRequest | None = None,
) -> MergeBackResponse:
    """Merge run branch back into source branch.

    Allowed when run is COMPLETED. Performs a pre-flight readiness check;
    returns 409 if any gate is unmet, or if a "merge" would add a secret to the
    source branch's history.
    """
    from orchestrator.api.routers.review import compute_readiness
    from orchestrator.git import get_branch_status, merge_back

    run = await graph_service.get_run(run_id)
    public_status = (await read_graph_lifecycle_view(session, run_id)).status
    if public_status != "completed":
        raise HTTPException(
            status_code=409,
            detail=f"Merge-back only allowed for COMPLETED runs, got {public_status}",
        )

    if not run.worktree_path or not run.source_branch:
        raise HTTPException(
            status_code=400,
            detail="Run does not have a worktree or source branch configured",
        )

    repo_path = config.paths.get_repos_path() / run.repo_name
    run_branch = f"orchestrator/run-{run.id}"
    branch_status = get_branch_status(repo_path, run_branch, run.source_branch)
    merge_disposition = await _get_merge_disposition(
        session,
        run=run,
        status=branch_status,
    )
    if merge_disposition.status != "ready":
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Merge-back is not ready",
                "merge_disposition": merge_disposition.model_dump(),
            },
        )

    # Pre-flight readiness check — only hard-block on "fail" gates.
    # "pending" gates (e.g. no test run recorded) are warnings, not blockers.
    readiness = await compute_readiness(
        run, repo_path, test_runner, graph_store, GraphConflictResolutionJobs(session_factory)
    )
    failed_gates = [g for g in readiness.gates if g.status == "fail"]
    if failed_gates:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Merge readiness gates not met",
                "gates": [g.model_dump() for g in failed_gates],
            },
        )

    strategy = (request.strategy if request and request.strategy else None) or run.merge_strategy
    dirty_action = request.dirty_action if request else None
    worktree_path = Path(run.worktree_path) if run.worktree_path else None
    check_history = None
    if strategy != "squash":
        projection, _, _ = await graph_store.load_projection_with_tail(
            run_id, persist_checkpoint=False
        )
        check_history = partial(
            refuse_committed_secrets, repo_path, policy=run_file_state_policy(projection)
        )
    sha = merge_back(
        repo_path,
        run_branch,
        run.source_branch,
        strategy=strategy,
        worktree_path=worktree_path,
        dirty_action=dirty_action,
        check_history=check_history,
    )
    await emitter.emit(
        RunMergeBackCompleted(
            timestamp=datetime.now(timezone.utc),
            run_id=run_id,
            source_branch=run.source_branch,
            run_branch=run_branch,
            merge_commit=sha,
            strategy=strategy,
        )
    )
    await commit_with_event_outbox(session)

    return MergeBackResponse(
        merge_commit=sha,
        strategy=strategy,
        message=f"Merged {run_branch} into {run.source_branch} via {strategy}",
    )
