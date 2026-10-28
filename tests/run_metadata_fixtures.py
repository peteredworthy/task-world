"""Real current-schema fixture writes, never imported by application code.

Acceptance tests use the public API/canonical command path. These helpers supply
varied metadata rows for query tests without retaining production mutation APIs.
No step/task/attempt state is stored.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.db import RunModel, RunRepository, create_wired_event_store_v2
from orchestrator.state import ModelTokenUsage, Run
from orchestrator.workflow import build_create_run_command, handle_create_run


async def persist_run_fixture(session: AsyncSession, run: Run) -> Run:
    if await session.get(RunModel, run.id) is None:
        await handle_create_run(
            build_create_run_command(run),
            create_wired_event_store_v2(session, include_outbox=False),
            session,
        )
    await session.merge(_fixture_row(run))
    await session.flush()
    return await RunRepository(session).get(run.id)


def _fixture_row(run: Run) -> RunModel:
    """Build current-schema rows solely for isolated repository fixtures."""
    # Convert env_file_specs to JSON
    env_specs_json = [spec.model_dump(mode="json") for spec in run.env_file_specs]

    return RunModel(
        id=run.id,
        repo_name=run.repo_name,
        status=run.status.value,
        pause_reason=run.pause_reason,
        last_error=run.last_error,
        routine_id=run.routine_id,
        routine_sha=run.routine_sha,
        routine_source=run.routine_source.value if run.routine_source else None,
        routine_embedded=run.routine_embedded,
        routine_path=run.routine_path,
        routine_commit=run.routine_commit,
        parent_run_id=run.parent_run_id,
        parent_task_id=run.parent_task_id,
        parent_slice_id=run.parent_slice_id,
        oversight_state=run.oversight_state,
        runner_type=run.agent_runner_type.value if run.agent_runner_type else None,
        runner_config=run.agent_runner_config,
        verifier_model=run.verifier_model,
        worktree_enabled=run.worktree_enabled,
        worktree_path=run.worktree_path,
        delete_worktree_on_completion=run.delete_worktree_on_completion,
        source_branch=run.source_branch,
        source_branch_sha=run.source_branch_sha,
        intended_seed_sha=run.intended_seed_sha,
        merge_strategy=run.merge_strategy,
        config=run.config,
        env_file_specs=env_specs_json,
        env_source_dir=run.env_source_dir,
        created_at=run.created_at,
        updated_at=run.updated_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        runner_started_at=run.agent_runner_started_at,
        total_duration_ms=run.total_duration_ms,
        total_num_actions=run.total_num_actions,
        token_usage_by_model=(
            [_usage_to_persistence(u) for u in run.token_usage_by_model]
            if run.token_usage_by_model
            else None
        ),
    )


def _usage_to_persistence(usage: ModelTokenUsage) -> dict[str, Any]:
    """Serialize public usage plus internal graph provenance when present."""
    record = usage.model_dump(mode="json")
    if usage.graph_usage_key is not None:
        record["graph_usage_key"] = usage.graph_usage_key
    if usage.graph_usage_num_actions is not None:
        record["graph_usage_num_actions"] = usage.graph_usage_num_actions
    return record
