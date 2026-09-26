"""Guard the run prerequisite of a legacy task command in its write transaction."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import update
from sqlalchemy.engine import CursorResult

from orchestrator.config import RunStatus
from orchestrator.db import RunModel
from orchestrator.workflow.engine.errors import InvalidTransitionError
from orchestrator.workflow.legacy_policy import (
    LegacyTaskRunAction,
    decide_legacy_task_run_admission,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from orchestrator.state import Run


async def reserve_legacy_task_run(
    session: AsyncSession, run: Run, action: LegacyTaskRunAction
) -> None:
    """Decide from a loaded run and reserve its matching status/position."""
    if run.execution_mode != "legacy":
        raise InvalidTransitionError("graph lifecycle", action.value)
    decision = decide_legacy_task_run_admission(run.status, action)
    if not decision.accepted:
        raise InvalidTransitionError(run.status.value, decision.reason or action.value)
    reserved = await session.execute(
        update(RunModel)
        .where(
            RunModel.id == run.id,
            RunModel.execution_mode == "legacy",
            RunModel.status == RunStatus(run.status).value,
            RunModel.current_step_index == run.current_step_index,
        )
        .values(updated_at=RunModel.updated_at)
    )
    if cast(CursorResult[Any], reserved).rowcount != 1:
        raise InvalidTransitionError("stale run", action.value)
