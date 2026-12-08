"""Durable worktree ownership admission for manual review writes."""

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.db import EventV2Model
from orchestrator.graph import execution_attempts_view, leases_view
from orchestrator.graph_runtime.conflict_resolution import GraphConflictResolutionJobs
from orchestrator.graph_runtime.errors import ProcessQuiescenceError, StaleProjectionError
from orchestrator.graph_runtime.gate_ownership import GateOwnershipEvidence
from orchestrator.graph_runtime.semantic_workspace_ownership import latest_workspace_owners
from orchestrator.graph_runtime.store import GraphEventStore, GraphReadModelUnavailable


async def require_review_runner_idle(
    sessions: async_sessionmaker[AsyncSession], run_id: str
) -> None:
    """Refuse immediately if a runner can still own the checkout."""
    async with sessions() as session:
        try:
            projection, _, _ = await GraphEventStore(session).load_projection_with_tail(
                run_id, persist_checkpoint=False
            )
        except (StaleProjectionError, GraphReadModelUnavailable) as exc:
            raise ProcessQuiescenceError("runner ownership is unavailable") from exc
        if any(
            lease.state in {"active", "suspended"} for lease in leases_view(projection).values()
        ) or any(
            attempt.state not in {"recovered", "finalized"}
            for attempt in execution_attempts_view(projection).values()
        ):
            raise ProcessQuiescenceError("runner execution is still unsettled")

    if await GraphConflictResolutionJobs(sessions).has_active(run_id):
        raise ProcessQuiescenceError("conflict-resolution runner owns the checkout")


async def require_review_worktree_idle(
    sessions: async_sessionmaker[AsyncSession], run_id: str, worktree_path: str
) -> None:
    """Verify every durable owner while holding checkout ownership."""
    await require_review_runner_idle(sessions, run_id)
    async with sessions() as session:
        await _require_gates_settled(session, run_id)
        await _require_commits_settled(session, run_id, worktree_path)
    if await latest_workspace_owners(sessions, run_id):
        raise ProcessQuiescenceError("Git checkout workspace ownership is still unsettled")


async def _require_gates_settled(session: AsyncSession, run_id: str) -> None:
    latest = (
        select(func.max(EventV2Model.position))
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type == "graph_submission_gate_audited",
            func.json_extract(EventV2Model.payload, "$.phase") == "gate_ownership",
        )
        .group_by(
            func.json_extract(EventV2Model.payload, "$.execution_id"),
            func.json_extract(EventV2Model.payload, "$.report.ownership_id"),
        )
    )
    reports = await session.stream_scalars(
        select(func.json_extract(EventV2Model.payload, "$.report")).where(
            EventV2Model.position.in_(latest)
        )
    )
    async for report in reports:
        try:
            evidence = GateOwnershipEvidence.model_validate_json(report)
        except ValidationError as exc:
            raise ProcessQuiescenceError("gate ownership evidence is invalid") from exc
        if evidence.state != "workspace_settled":
            raise ProcessQuiescenceError(
                f"gate workspace ownership is still unsettled ({evidence.state})"
            )


async def _require_commits_settled(session: AsyncSession, run_id: str, worktree_path: str) -> None:
    latest = (
        select(func.max(EventV2Model.position))
        .where(
            EventV2Model.aggregate_id == run_id,
            EventV2Model.event_type.in_(
                (
                    "run_worktree_commit_requested",
                    "run_worktree_commit_completed",
                    "run_worktree_commit_failed",
                )
            ),
            func.json_extract(EventV2Model.payload, "$.worktree_path") == worktree_path,
        )
        .group_by(
            func.json_extract(EventV2Model.payload, "$.commit_type"),
            func.json_extract(EventV2Model.payload, "$.task_id"),
            func.json_extract(EventV2Model.payload, "$.attempt_id"),
        )
    )
    pending = await session.scalar(
        select(EventV2Model.position)
        .where(
            EventV2Model.position.in_(latest),
            EventV2Model.event_type == "run_worktree_commit_requested",
        )
        .limit(1)
    )
    if pending is not None:
        raise ProcessQuiescenceError("Git checkout commit ownership is still unsettled")
