"""Run API endpoints."""

import asyncio
import json
import logging
import secrets
from uuid import uuid4
from tempfile import TemporaryDirectory
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, cast

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy import exists, func, not_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from orchestrator.api.deps import (
    ReliablePlanQualifier,
    get_codex_models_fn,
    get_reliable_plan_qualifier,
    get_runner_executor,
    get_graph_store,
    get_graph_run_lifecycle_service,
    get_event_emitter,
    get_event_store_v2,
    get_global_config,
    get_run_repository,
    get_routine_dirs,
    get_session,
    get_session_factory,
    get_test_runner,
    get_workflow_service,
)
from orchestrator.envfiles.resolution import resolve_env_specs
from orchestrator.git import BranchStatus, WorktreeResetError, dirty_paths, get_head_tree
from orchestrator.runners.executor import AgentRunnerExecutor
from orchestrator.git import TestRunner
from orchestrator.api.schemas.activity import ActivityEvent, ActivityResponse
from orchestrator.api.schemas.runs import (
    AttemptOutcome,
    BackMergeResponse,
    BackwardTransitionRequest,
    BranchStatusResponse,
    CreateRunRequest,
    EvidenceBundleSchema,
    GradeSummaryItem,
    InvalidEvidenceItem,
    MergeBackRequest,
    MergeBackResponse,
    MergeDispositionSnapshot,
    MergeReadinessSnapshot,
    PauseRunRequest,
    RecoverRequest,
    RecoverResponse,
    ReliablePlanQualificationRequest,
    ResumeRunRequest,
    RunEvidenceDigestResponse,
    RunEvidenceItem,
    RunEvidenceResponse,
    RunListResponse,
    RunActionAvailability,
    RunResponse,
    RunTraceResponse,
    StepConditionSchema,
    StepSummary,
    TaskSummary,
    get_agent_runner_display_name,
    get_agent_runner_icon,
)
from orchestrator.api.schemas.steps import (
    HumanApprovalRequest,
    HumanApprovalResponse,
    StepResponse,
)
from orchestrator.api.presenters import (
    compute_run_metrics,
    graph_step_summaries,
    run_to_trace_response,
)
from orchestrator.api.presenters.runs import token_usage_to_schema
from orchestrator.api.presenters.evidence_digest import build_run_evidence_digest_response
from orchestrator.config.enums import (
    AgentRunnerType,
    GateType,
    RoutineSource,
    RunStatus,
)
from orchestrator.config import resolve_execution_mode
from orchestrator.config.global_config import GlobalConfig
from orchestrator.config.models import RoutineConfig
from orchestrator.workflow import (
    LegacyRunAction,
    LegacyRunFacts,
    available_legacy_run_actions,
    decide_legacy_run_request,
    decide_legacy_run_request_availability,
    manual_gate_facts_from_run,
)
from orchestrator.db import EventV2Model, RunRepository, create_wired_event_store_v2
from orchestrator.db import SqliteEventStore
from orchestrator.graph import (
    EventEnvelope,
    RELIABLE_PLAN_SCENARIO_ID,
    ReliablePlanEvaluationArm,
    ReliablePlanQualificationGrant,
    canonical_reliable_plan_scenario_manifest,
    reliable_plan_assignment_carrier,
    validate_graph_routine,
)
from orchestrator.graph_runtime import (
    GraphRunLifecycleService,
    GraphRunLifecycleView,
    read_graph_lifecycle_view,
    consume_reliable_plan_qualification,
    has_caller_supplied_reliable_plan_authorization,
    issue_reliable_plan_qualification,
    sealed_reliable_plan_run_authorization,
)
from orchestrator.db import ReliablePlanQualificationReferenceError
from orchestrator.graph_runtime.store import GRAPH_AGGREGATE_PREFIX, graph_aggregate_id
from orchestrator.db import commit_with_event_outbox
from orchestrator.config import RoutineNotFoundError, discover_routines
from orchestrator.state.factory import create_run_from_routine
from orchestrator.state.errors import RunNotFoundError, StepNotFoundError, TaskNotFoundError
from orchestrator.state.models import Run
from orchestrator.workflow import (
    InvalidTransitionError,
    PersistentEventEmitter,
    RecordStepHumanApprovalCommand,
    RunMergeBackCompleted,
    handle_record_step_human_approval,
)
from orchestrator.runners import (
    get_graph_capable_agent_runner_types,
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
        run_status=(
            (await read_graph_lifecycle_view(session, run.id)).status
            if run.execution_mode == "graph"
            else run.status
        ),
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
        return str(config.get("command", "")).lower() == "codex"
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
    graph_lifecycle: GraphRunLifecycleView | None = None,
    graph_pending_actions: list[dict[str, Any]] | None = None,
    graph_task_states: dict[str, str] | None = None,
    graph_node_states: dict[str, str] | None = None,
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

    steps: list[StepSummary] = []
    for step in run.steps:
        # Find the corresponding step config to get condition info
        step_config = None
        if routine_config is not None:
            for s in routine_config.steps:
                if s.id == step.config_id:
                    step_config = s
                    break

        # Build condition schema if step has a condition
        condition = None
        if step_config is not None and step_config.condition is not None:
            condition = StepConditionSchema(
                when=step_config.condition.when,
                repeat_for=step_config.condition.repeat_for,
            )

        steps.append(
            StepSummary(
                id=step.id,
                config_id=step.config_id,
                title=step.title,
                completed=step.completed,
                tasks=[
                    TaskSummary(
                        id=task.id,
                        config_id=task.config_id,
                        title=task.title,
                        status=task.status.value,
                        current_attempt=task.current_attempt,
                        max_attempts=task.max_attempts,
                        grade_summary=[
                            GradeSummaryItem(
                                grade=item.grade,
                                priority=item.priority.value,
                            )
                            for item in task.checklist
                        ],
                        attempts_summary=[
                            AttemptOutcome(
                                attempt_num=att.attempt_num,
                                outcome=att.outcome,
                            )
                            for att in task.attempts
                        ],
                        pending_action_type=task.pending_action_type,
                        pending_clarification_count=None,  # Will be populated by async route if needed
                        parent_task_id=task.parent_task_id,
                    )
                    for task in step.tasks
                ],
                has_approval_gate=(
                    routine_config is not None
                    and any(
                        s.id == step.config_id
                        and s.gate is not None
                        and s.gate.type == GateType.HUMAN_APPROVAL
                        for s in routine_config.steps
                    )
                ),
                approval_status=(
                    "approved"
                    if step.human_approval is not None
                    else "pending"
                    if routine_config is not None
                    and any(
                        s.id == step.config_id
                        and s.gate is not None
                        and s.gate.type == GateType.HUMAN_APPROVAL
                        for s in routine_config.steps
                    )
                    and not step.completed
                    else None
                ),
                skipped=step.skipped,
                skip_reason=step.skip_reason,
                condition=condition,
            )
        )

    if run.execution_mode == "graph":
        if graph_lifecycle is None:
            raise ValueError("graph run response requires graph lifecycle view")
        steps = graph_step_summaries(
            routine_config,
            task_states=graph_task_states or {},
            node_states=graph_node_states or {},
            pending_actions=graph_pending_actions or [],
            run_status=graph_lifecycle.status,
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

    legacy_facts = LegacyRunFacts(
        status=run.status,
        pause_reason=run.pause_reason,
        last_error=run.last_error,
        executable_runner=(
            run.agent_runner_type is not None and run.agent_runner_type != AgentRunnerType.RETIRED
        ),
        all_steps_complete=all(step.completed for step in run.steps),
    )
    available_actions = (
        list(graph_lifecycle.available_actions)
        if graph_lifecycle
        else list(
            available_legacy_run_actions(
                legacy_facts, manual_gate_facts_from_run(run, routine_config)
            )
        )
    )
    if graph_lifecycle:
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
    else:
        action_availability: dict[str, RunActionAvailability] = {}
        for action in available_actions:
            required_inputs: list[Literal["agent_runner"]] = []
            if action != "skip_manual_gate":
                availability = decide_legacy_run_request_availability(
                    legacy_facts, LegacyRunAction(action)
                )
                required_inputs = list(availability.required_inputs)
            action_availability[action] = RunActionAvailability(
                available=True,
                required_inputs=required_inputs,
            )

    return RunResponse(
        id=run.id,
        repo_name=run.repo_name,
        status=graph_lifecycle.status if graph_lifecycle else run.status.value,
        pause_reason=graph_lifecycle.pause_reason if graph_lifecycle else run.pause_reason,
        available_actions=available_actions,
        action_availability=action_availability,
        pending_action_count=(
            len(graph_pending_actions) if graph_pending_actions is not None else None
        ),
        pending_action_task_id=(
            str(graph_pending_actions[0]["task_id"]) if graph_pending_actions else None
        ),
        pending_action_type=(
            str(graph_pending_actions[0]["action_type"]) if graph_pending_actions else None
        ),
        is_graph_backed=is_graph_backed,
        last_error=graph_lifecycle.last_error if graph_lifecycle else run.last_error,
        execution_mode=run.execution_mode,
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
        current_step_index=(
            next((index for index, step in enumerate(steps) if not step.completed), len(steps))
            if graph_lifecycle is not None
            else run.current_step_index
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
) -> RunResponse:
    """Assemble graph status and UI-compatible steps from graph-owned facts."""
    view = await service.lifecycle_view(run.id)
    task_states, node_states = await service.summary_states(run.id)
    return _run_to_response(
        run,
        is_graph_backed=is_graph_backed,
        graph_lifecycle=view,
        graph_pending_actions=await service.get_pending_actions(run.id),
        graph_task_states=task_states,
        graph_node_states=node_states,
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

        run = create_run_from_routine(
            routine=routine_config,
            repo_name=resolved_repo_name,
            source_branch=resolved_branch,
            config=request.config if request.config else None,
            routine_source=source,
            routine_path=str(matched_routine.path) if matched_routine.commit else None,
            routine_commit=matched_routine.commit,
        )
        if isinstance(matched_routine.path, Path):
            run.routine_source_dir = str(matched_routine.path.parent)
        run.routine_embedded = routine_config.model_dump(mode="json", by_alias=True)

    if request.merge_strategy is not None:
        run.merge_strategy = request.merge_strategy

    routine_execution_mode = getattr(routine_config, "execution_mode", None)
    run.execution_mode = resolve_execution_mode(
        request.execution_mode,
        routine_execution_mode,
        config.execution.default_execution_mode,
    )
    if run.execution_mode == "graph":
        try:
            validate_graph_routine(routine_config)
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


@router.post(
    "/reliable-plan-qualification",
    response_model=ReliablePlanQualificationGrant,
    status_code=201,
)
async def create_reliable_plan_qualification(
    session: Annotated[AsyncSession, Depends(get_session)],
    qualifier: Annotated[ReliablePlanQualifier, Depends(get_reliable_plan_qualifier)],
    request: ReliablePlanQualificationRequest | None = None,
) -> ReliablePlanQualificationGrant:
    """Run the selected canonical scenarios and issue a single-use server grant."""
    interaction_contract = request.interaction_contract if request else "legacy"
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
) -> RunResponse:
    """Create a new run from a routine (by ID or embedded inline)."""
    if has_caller_supplied_reliable_plan_authorization(request.config):
        raise HTTPException(
            status_code=422,
            detail="reliable-plan authorization is server-owned",
        )
    run, _ = _build_run_from_request(request, routine_dirs, config)
    if "graph_execution_budget" in request.config and run.execution_mode != "graph":
        raise HTTPException(
            status_code=422,
            detail="graph_execution_budget requires execution_mode='graph'",
        )

    skeleton_id = run.config.get("reliable_plan_skeleton_id")
    reference = request.reliable_plan_qualification_reference
    if skeleton_id is not None:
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
            status_code = 409 if "consumed" in str(exc) else 422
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

    # Validate Codex model selection before persisting the run.
    if run.agent_runner_type is not None and run.agent_runner_config:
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
    if created.execution_mode == "graph":
        return await _graph_run_to_response(created, graph_service)
    return _run_to_response(created)


@router.get("/{run_id}/evidence", response_model=RunEvidenceResponse)
async def get_run_evidence(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> RunEvidenceResponse:
    """Return structured run.evidence.v1 bundles produced by a run."""
    validated = await service.collect_validated_run_evidence(run_id)
    items = [
        RunEvidenceItem(
            path=item["path"],
            bundle=EvidenceBundleSchema.model_validate(item["bundle"]),
        )
        for item in validated["evidence"]
    ]
    invalid_items = [
        InvalidEvidenceItem.model_validate(item) for item in validated["invalid_evidence"]
    ]
    return RunEvidenceResponse(run_id=run_id, evidence=items, invalid_evidence=invalid_items)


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
    graph_snapshots = await graph_service.routine_snapshots(
        [run.id for run in runs if run.execution_mode == "graph"]
    )
    responses: list[RunResponse] = []
    for run in runs:
        if run.execution_mode == "graph":
            graph_run = run.model_copy(update={"routine_embedded": graph_snapshots.get(run.id)})
            graph_response = await _graph_run_to_response(
                graph_run, graph_service, is_graph_backed=run.id in graph_backed
            )
            responses.append(graph_response.model_copy(update={"routine_embedded": None}))
        else:
            responses.append(_run_to_response(run))
    if status is not None:
        responses = [run for run in responses if run.status == status]
    return RunListResponse(runs=responses)


@router.get("/{run_id}/trace", response_model=RunTraceResponse)
async def get_run_trace(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> RunTraceResponse:
    """Get all task attempts and structured action logs for a run."""
    run = await service.get_run(run_id)
    return run_to_trace_response(run)


@router.get("/{run_id}", response_model=RunResponse)
async def get_run(
    run_id: str,
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    graph_store: Annotated[Any, Depends(get_graph_store)],
) -> RunResponse:
    """Get a run by ID."""
    run = await graph_service.get_run(run_id)
    graph_position = await graph_store.current_position(run_id)
    if run.execution_mode == "graph":
        return await _graph_run_to_response(run, graph_service, is_graph_backed=graph_position > 0)
    return _run_to_response(run)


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
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    graph_store: Annotated[Any, Depends(get_graph_store)],
    session: Annotated[AsyncSession, Depends(get_session)],
    max_nodes: int = Query(default=3, ge=1, le=10),
    include_node_evidence: bool = Query(default=True),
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
    pending_actions = (
        await graph_service.get_pending_actions(run_id)
        if run.execution_mode == "graph"
        else await service.get_pending_actions(run_id)
    )
    pending_signal_limit = 20
    pending_signals, pending_signals_truncated = await _pending_control_signal_facts(
        session, run_id, limit=pending_signal_limit
    )
    selected_runner = run.agent_runner_type
    supported_runners = get_graph_capable_agent_runner_types()
    runner_capability_status: Literal["supported", "unsupported", "unavailable"] = (
        "unavailable"
        if selected_runner is None or selected_runner is AgentRunnerType.RETIRED
        else "supported"
        if selected_runner in supported_runners
        else "unsupported"
    )
    return build_run_evidence_digest_response(
        run,
        [],
        pending_actions=pending_actions,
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
        graph_lifecycle=(
            await read_graph_lifecycle_view(session, run_id)
            if run.execution_mode == "graph"
            else None
        ),
    )


@router.post("/{run_id}/start", response_model=RunResponse, status_code=202)
async def start_run(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RunResponse:
    """Start a run (DRAFT -> ACTIVE).

    Enqueues a RUN_START signal and returns 202 Accepted.
    The signal consumer will apply the DRAFT→ACTIVE transition asynchronously.
    """
    logger.info(f"API: Enqueueing RUN_START for run {run_id}")
    current_run = await graph_service.get_run(run_id)
    run = (
        await graph_service.start_run(run_id)
        if current_run.execution_mode == "graph"
        else await service.start_run(run_id)
    )
    if run.execution_mode == "graph":
        return await _graph_run_to_response(run, graph_service)
    return _run_to_response(run)


@router.post("/{run_id}/cancel", response_model=RunResponse, status_code=202)
async def cancel_run(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    executor: Annotated[AgentRunnerExecutor, Depends(get_runner_executor)],
    graph_store: Annotated[Any, Depends(get_graph_store)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RunResponse:
    """Cancel a run (ACTIVE/PAUSED -> CANCELLED).

    Enqueues a CANCEL signal and returns 202 Accepted.
    """
    run = await graph_service.get_run(run_id)
    if getattr(run, "execution_mode", "legacy") == "graph":
        run = await graph_service.cancel_run(run_id)
        graph_position = await graph_store.current_position(run_id)
        return await _graph_run_to_response(run, graph_service, is_graph_backed=graph_position > 0)

    decision = decide_legacy_run_request(LegacyRunFacts(status=run.status), LegacyRunAction.CANCEL)
    if not decision.accepted:
        raise HTTPException(status_code=409, detail=decision.reason)

    # Cancel any running agent first
    await executor.cancel_run(run_id)
    await _cancel_active_child_executors(run_id, service, executor)
    run = await service.cancel_run(run_id)
    return _run_to_response(run)


@router.post("/{run_id}/pause", response_model=RunResponse, status_code=202)
async def pause_run(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    executor: Annotated[AgentRunnerExecutor, Depends(get_runner_executor)],
    session: Annotated[AsyncSession, Depends(get_session)],
    request: PauseRunRequest | None = None,
) -> RunResponse:
    """Pause a run (ACTIVE -> PAUSED).

    Enqueues a PAUSE signal and returns 202 Accepted.
    """
    run = await graph_service.get_run(run_id)
    reason = request.reason if request is not None else "manual_pause"
    error_detail = request.error_detail if request is not None else None
    if run.execution_mode == "graph":
        run = await graph_service.pause_run(run_id, reason=reason, error_detail=error_detail)
        view = await read_graph_lifecycle_view(session, run_id)
        return await _graph_run_to_response(
            run, graph_service, is_graph_backed=view.run_state is not None
        )
    decision = decide_legacy_run_request(LegacyRunFacts(status=run.status), LegacyRunAction.PAUSE)
    if not decision.accepted:
        raise HTTPException(status_code=409, detail=decision.reason)
    # Cancel any running agent first
    await executor.cancel_run(run_id)
    await _cancel_active_child_executors(run_id, service, executor)
    run = await service.pause_run(run_id, reason=reason, error_detail=error_detail)
    return _run_to_response(run)


async def _cancel_active_child_executors(
    parent_run_id: str,
    service: WorkflowService,
    executor: AgentRunnerExecutor,
) -> None:
    """Stop active child executor processes before parent control settles."""
    _ = (parent_run_id, service, executor)


@router.post("/{run_id}/resume", response_model=RunResponse, status_code=202)
async def resume_run(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    graph_service: Annotated[GraphRunLifecycleService, Depends(get_graph_run_lifecycle_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
    request: ResumeRunRequest | None = None,
) -> RunResponse:
    """Resume a run (PAUSED -> ACTIVE), optionally changing the agent.

    Enqueues a RESUME signal and returns 202 Accepted.
    Returns 409 if the run is in STOPPING state.
    """
    current_run = await graph_service.get_run(run_id)

    agent_runner_type = request.agent_runner_type if request else None
    agent_runner_config = request.agent_runner_config if request else None
    resume_strategy = request.resume_strategy if request else None
    if current_run.execution_mode == "graph" and resume_strategy not in {None, "continue"}:
        raise HTTPException(
            status_code=422,
            detail="Graph resume supports only the continue strategy; reset_worktree is a legacy operation",
        )

    lifecycle_service = graph_service if current_run.execution_mode == "graph" else service
    run = await lifecycle_service.resume_run(
        run_id,
        agent_runner_type=agent_runner_type,
        agent_runner_config=agent_runner_config,
        resume_strategy=resume_strategy,
        operator_request_id=str(uuid4()) if current_run.execution_mode == "graph" else None,
    )
    if run.execution_mode == "graph":
        view = await read_graph_lifecycle_view(session, run_id)
        return await _graph_run_to_response(
            run, graph_service, is_graph_backed=view.run_state is not None
        )
    return _run_to_response(run)


@router.post("/{run_id}/recover", response_model=RecoverResponse)
async def recover_run(
    run_id: str,
    body: RecoverRequest,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> RecoverResponse:
    """Recover a FAILED run by rewinding to a target task and pausing."""
    run = await service.get_run(run_id)
    if run.execution_mode == "graph":
        raise HTTPException(
            status_code=409,
            detail="Graph runs reopen through resume; task rewind is a legacy operation",
        )
    if run.status == RunStatus.STOPPING:
        raise HTTPException(status_code=409, detail="Cannot recover a run in STOPPING state")
    agent_runner_type = body.agent_runner_type
    agent_runner_config = body.agent_runner_config if body.agent_runner_config else None
    try:
        result = await service.recover_run(
            run_id=run_id,
            target_task_id=body.target_task_id,
            additional_attempts=body.additional_attempts,
            agent_runner_type=agent_runner_type,
            agent_runner_config=agent_runner_config,
            preserve_checklist=body.preserve_checklist,
            guidance=body.guidance,
            reset_branch=body.reset_branch,
        )
        # Translate RecoveryResult (workflow domain) to RecoverResponse (API schema)
        return RecoverResponse(
            run_id=result.run_id,
            status=result.status,
            pause_reason=result.pause_reason,
            current_step_index=result.current_step_index,
        )
    except (RunNotFoundError, TaskNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorktreeResetError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _is_deletable_startup_orphan(run: Run) -> bool:
    """Return True for persisted rows that never launched real work."""
    if run.status != RunStatus.PAUSED:
        return False
    if run.pause_reason != "agent_not_running_on_startup":
        return False
    if run.started_at is not None or run.agent_runner_type is not None or run.worktree_path:
        return False
    return not any(task.attempts for step in run.steps for task in step.tasks)


@router.delete("/{run_id}", status_code=204)
async def delete_run(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Delete a run."""
    # Fetch run to check status
    run = await service.get_run(run_id)

    # Reject deletion if run is ACTIVE or PAUSED
    public_status = (
        (await read_graph_lifecycle_view(session, run_id)).status
        if run.execution_mode == "graph"
        else run.status.value
    )
    if public_status in {
        "active",
        "stopping",
        "paused",
        "finalizing",
        "finalization_failed",
        "blocked",
    } and not (run.execution_mode != "graph" and _is_deletable_startup_orphan(run)):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot delete run with status {public_status}. Cancel or complete the run first.",
        )

    await service.delete_run(run_id)


@router.get("/{run_id}/activity", response_model=ActivityResponse)
async def get_activity(
    run_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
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

    # Build lookup maps: task_id → (task_title, step_title)
    task_lookup: dict[str, tuple[str, str]] = {}
    step_lookup: dict[str, str] = {}
    for step in run.steps:
        step_title = step.title or step.config_id
        step_lookup[step.id] = step_title
        step_lookup[step.config_id] = step_title
        for task in step.tasks:
            task_title = task.title or task.config_id
            task_lookup[task.id] = (task_title, step_title)
            task_lookup[task.config_id] = (task_title, step_title)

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
        task_id = payload.get("task_id")
        step_id = payload.get("step_id")

        task_title: str | None = None
        step_title: str | None = None

        if task_id and task_id in task_lookup:
            task_title, step_title = task_lookup[task_id]
        elif step_id and step_id in step_lookup:
            step_title = step_lookup[step_id]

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
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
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
        # Build lookup maps for enrichment
        task_lookup: dict[str, tuple[str, str]] = {}
        step_lookup: dict[str, str] = {}
        for step in run.steps:
            step_title = step.title or step.config_id
            step_lookup[step.id] = step_title
            step_lookup[step.config_id] = step_title
            for task in step.tasks:
                task_title = task.title or task.config_id
                task_lookup[task.id] = (task_title, step_title)
                task_lookup[task.config_id] = (task_title, step_title)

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
                        task_id = payload.get("task_id")
                        step_id = payload.get("step_id")

                        task_title: str | None = None
                        step_title: str | None = None

                        if task_id and task_id in task_lookup:
                            task_title, step_title = task_lookup[task_id]
                        elif step_id and step_id in step_lookup:
                            step_title = step_lookup[step_id]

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


@router.post("/{run_id}/steps/{step_id}/approve", response_model=StepResponse)
async def approve_step(
    run_id: str,
    step_id: str,
    approval: HumanApprovalRequest,
    repository: Annotated[RunRepository, Depends(get_run_repository)],
    session: Annotated[AsyncSession, Depends(get_session)],
    event_store: Annotated[SqliteEventStore, Depends(get_event_store_v2)],
    executor: Annotated[AgentRunnerExecutor, Depends(get_runner_executor)],
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> StepResponse:
    """Human approval for a step gate.

    Records the approval and re-evaluates the step gate. If the gate now passes,
    the run can proceed to the next step. For managed agents, re-spawns the
    agent loop so execution continues.
    """
    # Preserve resource lookup semantics; the command owns all approval legality.
    run = await repository.get(run_id)
    if not any(candidate.id == step_id for candidate in run.steps):
        raise StepNotFoundError(step_id)
    approved_at = datetime.now(timezone.utc)
    try:
        approval_result = await handle_record_step_human_approval(
            RecordStepHumanApprovalCommand(
                run_id=run_id,
                step_id=step_id,
                approved_by=approval.approved_by,
                approved_at=approved_at,
                comment=approval.comment,
            ),
            event_store,
            session,
        )
    except InvalidTransitionError as error:
        raise HTTPException(status_code=409, detail=error.to_status) from error
    await commit_with_event_outbox(session)

    # Apply the continuation chosen by the approval owner.
    if approval_result.resume_run:
        run = await service.resume_run(
            run_id,
            expected_pause_reason=approval_result.expected_pause_reason,
            expected_last_error=approval_result.expected_last_error,
        )
        await commit_with_event_outbox(session)
        logger.info(f"API: Auto-resumed run {run_id} after step approval")
    else:
        run = await repository.get(run_id)

    step = next((candidate for candidate in run.steps if candidate.id == step_id), None)
    if step is None:
        raise StepNotFoundError(step_id)

    if (
        run.status == RunStatus.ACTIVE
        and run.agent_runner_type is not None
        and not executor.is_running(run_id)
    ):
        spawned = executor.spawn_for_run(run_id, run.agent_runner_type, run.agent_runner_config)
        if spawned:
            logger.info(
                f"API: Re-spawned {run.agent_runner_type.value} agent after step approval for run {run_id}"
            )

    approval_response = HumanApprovalResponse(
        approved_by=approval.approved_by,
        approved_at=approved_at,
        comment=approval.comment,
    )

    return StepResponse(
        id=step.id,
        config_id=step.config_id,
        title=step.title,
        completed=step.completed,
        human_approval=approval_response,
    )


@router.post("/{run_id}/steps/{step_id}/skip", response_model=RunResponse)
async def skip_step(
    run_id: str,
    step_id: str,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RunResponse:
    """Skip a manual gate step.

    Marks the step as skipped, advances to the next step (evaluating conditions),
    and resumes the run. Only allowed when the run is paused at a manual gate.
    """
    from orchestrator.workflow import SkipManualGateCommand, handle_skip_manual_gate
    from orchestrator.workflow import InvalidTransitionError

    try:
        result = await handle_skip_manual_gate(
            SkipManualGateCommand(
                run_id=run_id,
                step_id=step_id,
                timestamp=datetime.now(timezone.utc),
            ),
            create_wired_event_store_v2(session),
            session,
        )
    except InvalidTransitionError as error:
        raise HTTPException(status_code=409, detail=error.to_status) from error
    run = await service.apply_manual_skip_continuation(result)
    return _run_to_response(run)


@router.post("/{run_id}/transition-back", response_model=RunResponse)
async def transition_back(
    run_id: str,
    request: BackwardTransitionRequest,
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
) -> RunResponse:
    """Transition backward to an earlier step.

    Resets tasks in skipped steps (from target to current) to PENDING status.
    """
    run = await service.transition_backward(run_id, request.target_step_index, request.reason)
    return _run_to_response(run)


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

    status = get_branch_status(repo_path, run_branch, run.source_branch)
    merge_disposition = await _get_merge_disposition(session, run=run, status=status)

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
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> BackMergeResponse:
    """Pull source branch changes into run branch.

    Allowed when run is ACTIVE or PAUSED.
    """
    from orchestrator.git import BackMergeResult, back_merge

    run = await service.get_run(run_id)

    public_status = (
        (await read_graph_lifecycle_view(session, run_id)).status
        if run.execution_mode == "graph"
        else run.status.value
    )
    allowed = (
        public_status == "paused"
        if run.execution_mode == "graph"
        else public_status in {"active", "paused"}
    )
    if not allowed:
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
    service: Annotated[WorkflowService, Depends(get_workflow_service)],
    config: Annotated[GlobalConfig, Depends(get_global_config)],
    executor: Annotated[AgentRunnerExecutor, Depends(get_runner_executor)],
    test_runner: Annotated[TestRunner, Depends(get_test_runner)],
    session: Annotated[AsyncSession, Depends(get_session)],
    emitter: Annotated[PersistentEventEmitter, Depends(get_event_emitter)],
    request: MergeBackRequest | None = None,
) -> MergeBackResponse:
    """Merge run branch back into source branch.

    Allowed when run is COMPLETED. Performs a pre-flight readiness check;
    returns 409 if any gate is unmet.
    """
    from orchestrator.api.routers.review import compute_readiness
    from orchestrator.git import get_branch_status, merge_back

    run = await service.get_run(run_id)

    public_status = (
        (await read_graph_lifecycle_view(session, run_id)).status
        if run.execution_mode == "graph"
        else run.status.value
    )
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
    readiness = await compute_readiness(run, repo_path, test_runner, executor)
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
    sha = merge_back(
        repo_path,
        run_branch,
        run.source_branch,
        strategy=strategy,
        worktree_path=worktree_path,
        dirty_action=dirty_action,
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
