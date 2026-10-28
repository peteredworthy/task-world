"""Repository pattern for Run persistence."""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import distinct, select, update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from orchestrator.config.enums import (
    AgentRunnerType,
    RoutineSource,
    RunStatus,
)
from orchestrator.config import normalize_persisted_agent_runner_type
from orchestrator.db.orm.models import (
    RunModel,
)
from orchestrator.state.errors import RunNotFoundError
from orchestrator.state.models import (
    ModelTokenUsage,
    Run,
    StepState,
)

from orchestrator.time_utils import (
    ensure_utc as _core_ensure_utc,
    ensure_utc_optional as _core_ensure_utc_optional,
)

_UNSET = object()


def _usage_metrics(entries: list[dict[str, Any]] | None) -> tuple[int, int, int]:
    """Derive display metrics from immutable canonical usage facts."""
    usage = entries or []
    return (
        sum(int(item.get("gen_ai_usage_input_tokens", 0)) for item in usage),
        sum(int(item.get("gen_ai_usage_output_tokens", 0)) for item in usage),
        sum(
            int(item.get("gen_ai_usage_cache_read_input_tokens", 0))
            + int(item.get("gen_ai_usage_cache_creation_input_tokens", 0))
            for item in usage
        ),
    )


def _run_usage_metrics(model: RunModel) -> tuple[int, int, int]:
    """Derive display totals from the run's canonical usage facts."""
    return _usage_metrics(model.token_usage_by_model)


@dataclass(frozen=True)
class GraphLivenessRecord:
    """Graph supervision candidate identity; lifecycle comes from graph facts."""

    id: str


def _agent_runner_type(value: str | None) -> AgentRunnerType | None:
    """Parse persisted runner type, tolerating legacy runner markers."""
    if value is None or value in {"script", "user_managed"}:
        return None
    try:
        return normalize_persisted_agent_runner_type(value)
    except ValueError:
        logging.getLogger(__name__).warning(
            "Unknown persisted agent runner type %r; treating as unset", value
        )
        return None


def _ensure_utc(dt: datetime) -> datetime:
    """Ensure a datetime has UTC timezone info.

    SQLite does not store timezone info, so datetimes retrieved from the
    database are naive. This re-attaches UTC so they serialize with a Z
    suffix in JSON responses.
    """
    return _core_ensure_utc(dt)


def _ensure_utc_optional(dt: datetime | None) -> datetime | None:
    """Like _ensure_utc but accepts and returns None for optional fields."""
    return _core_ensure_utc_optional(dt)


def _eager_run_query(
    *,
    include_action_logs: bool = True,
    include_routine_embedded: bool = True,
) -> Any:  # noqa: ANN401
    """Build a select query with all relationships eagerly loaded.

    Args:
        include_action_logs: Retained for public caller compatibility.
        include_routine_embedded: If False, defers the routine_embedded
            column for list and summary endpoints.
    """
    query = select(RunModel)
    if not include_routine_embedded:
        query = query.options(defer(RunModel.routine_embedded))
    return query


def run_model_to_domain(
    model: RunModel,
    *,
    action_logs_loaded: bool = True,
    routine_embedded_loaded: bool = True,
) -> Run:
    """Convert ORM model to domain Pydantic model.

    The graph's step and task state comes from its event projection, so
    historical step rows never enter the run domain model.
    """
    steps: list[StepState] = []

    # Convert env_file_specs from JSON to EnvFileSpec models
    from orchestrator.config.models import EnvFileSpec

    env_specs_data: list[dict[str, Any]] = model.env_file_specs or []
    env_file_specs = [
        EnvFileSpec(
            relative_path=spec["relative_path"],
            promote_on_success=spec.get("promote_on_success", False),
        )
        for spec in env_specs_data
    ]

    total_tokens_read, total_tokens_write, total_tokens_cache = _run_usage_metrics(model)
    return Run(
        id=model.id,
        repo_name=model.repo_name,
        status=RunStatus(model.status),
        pause_reason=model.pause_reason,
        last_error=model.last_error,
        routine_id=model.routine_id,
        routine_sha=model.routine_sha,
        routine_source=RoutineSource(model.routine_source) if model.routine_source else None,
        routine_embedded=model.routine_embedded if routine_embedded_loaded else None,
        routine_path=model.routine_path,
        routine_commit=model.routine_commit,
        parent_run_id=model.parent_run_id,
        parent_task_id=model.parent_task_id,
        parent_slice_id=model.parent_slice_id,
        oversight_state=model.oversight_state or {},
        agent_runner_type=_agent_runner_type(model.runner_type),
        agent_runner_config=model.runner_config or {},
        verifier_model=model.verifier_model,
        worktree_enabled=bool(model.worktree_enabled),
        worktree_path=model.worktree_path,
        delete_worktree_on_completion=bool(model.delete_worktree_on_completion),
        source_branch=model.source_branch,
        source_branch_sha=model.source_branch_sha,
        intended_seed_sha=model.intended_seed_sha,
        merge_strategy=model.merge_strategy or "squash",
        config=model.config or {},
        env_file_specs=env_file_specs,
        env_source_dir=model.env_source_dir,
        steps=steps,
        created_at=_ensure_utc(model.created_at),
        updated_at=_ensure_utc(model.updated_at),
        started_at=_ensure_utc_optional(model.started_at),
        completed_at=_ensure_utc_optional(model.completed_at),
        agent_runner_started_at=_ensure_utc_optional(model.runner_started_at),
        total_tokens_read=total_tokens_read,
        total_tokens_write=total_tokens_write,
        total_tokens_cache=total_tokens_cache,
        total_duration_ms=model.total_duration_ms,
        total_num_actions=model.total_num_actions,
        token_usage_by_model=[
            ModelTokenUsage.model_validate(item) for item in (model.token_usage_by_model or [])
        ],
    )


class RunRepository:
    """Read-only query layer for run state. All mutations occur via command handlers in workflow/commands/."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def session(self) -> AsyncSession:
        """Expose session for internal methods."""
        return self._session

    async def get(self, run_id: str) -> Run:
        """Get a run by ID. Raises RunNotFoundError if not found."""
        result = await self._session.execute(
            _eager_run_query()
            .where(RunModel.id == run_id)
            .execution_options(populate_existing=True)
        )
        model = result.scalar_one_or_none()
        if model is None:
            raise RunNotFoundError(run_id)
        return run_model_to_domain(model)

    async def lock_run_for_coordination(self, run_id: str) -> Run:
        """Load a run after acquiring the parent coordination write lock."""
        await self._session.execute(
            sql_update(RunModel).where(RunModel.id == run_id).values(updated_at=RunModel.updated_at)
        )
        result = await self._session.execute(
            _eager_run_query()
            .where(RunModel.id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        model = result.scalar_one_or_none()
        if model is None:
            raise RunNotFoundError(run_id)
        return run_model_to_domain(model)

    async def list_all(
        self,
        limit: int | None = None,
        *,
        include_action_logs: bool = True,
        include_routine_embedded: bool = True,
    ) -> list[Run]:
        """List all runs, optionally limited to the most recent N runs."""
        query = _eager_run_query(
            include_action_logs=include_action_logs,
            include_routine_embedded=include_routine_embedded,
        ).order_by(RunModel.created_at.desc())
        if limit is not None:
            query = query.limit(limit)
        result = await self._session.execute(query)
        return [
            run_model_to_domain(
                m,
                action_logs_loaded=include_action_logs,
                routine_embedded_loaded=include_routine_embedded,
            )
            for m in result.scalars().all()
        ]

    async def list_by_repo(
        self,
        repo_name: str,
        *,
        include_action_logs: bool = True,
        include_routine_embedded: bool = True,
    ) -> list[Run]:
        """List runs filtered by repository name."""
        result = await self._session.execute(
            _eager_run_query(
                include_action_logs=include_action_logs,
                include_routine_embedded=include_routine_embedded,
            ).where(RunModel.repo_name == repo_name)
        )
        return [
            run_model_to_domain(
                m,
                action_logs_loaded=include_action_logs,
                routine_embedded_loaded=include_routine_embedded,
            )
            for m in result.scalars().all()
        ]

    async def list_graph_liveness_records(
        self,
        *,
        after_run_id: str | None = None,
        limit: int = 100,
    ) -> list[GraphLivenessRecord]:
        """Enumerate graph metadata without consulting compatibility status."""
        if limit < 1:
            raise ValueError("limit must be positive")
        query = select(RunModel.id).order_by(RunModel.id).limit(limit)
        if after_run_id is not None:
            query = query.where(RunModel.id > after_run_id)
        result = await self._session.execute(query)
        return [GraphLivenessRecord(id=run_id) for run_id in result.scalars()]

    async def list_recent(
        self,
        hours: int,
        *,
        include_action_logs: bool = True,
        include_routine_embedded: bool = True,
    ) -> list[Run]:
        """List runs created within the last N hours."""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        result = await self._session.execute(
            _eager_run_query(
                include_action_logs=include_action_logs,
                include_routine_embedded=include_routine_embedded,
            ).where(RunModel.created_at >= cutoff)
        )
        return [
            run_model_to_domain(
                m,
                action_logs_loaded=include_action_logs,
                routine_embedded_loaded=include_routine_embedded,
            )
            for m in result.scalars().all()
        ]

    async def list_repo_names(self) -> list[str]:
        """Return unique repo_name values from all runs."""
        result = await self._session.execute(
            select(distinct(RunModel.repo_name)).order_by(RunModel.repo_name)
        )
        return [row[0] for row in result.all()]
