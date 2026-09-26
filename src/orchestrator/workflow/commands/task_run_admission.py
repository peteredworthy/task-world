"""Guard the run prerequisite of a legacy task command in its write transaction."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import update

from orchestrator.config import RunStatus
from orchestrator.db import RunModel
from orchestrator.state import Run
from orchestrator.workflow.engine.errors import InvalidTransitionError
from orchestrator.workflow.legacy_policy import (
    LegacyTaskRunAction,
    decide_legacy_task_run_admission,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class LegacyTaskRunReservation:
    """Authoritative run facts returned by the write reservation."""

    status: RunStatus
    current_step_index: int


async def reserve_legacy_task_run(
    session: AsyncSession, run: Run | str, action: LegacyTaskRunAction
) -> LegacyTaskRunReservation:
    """Acquire the SQLite writer reservation before decision inputs are loaded.

    Passing an id is the guarded application contract: the no-op UPDATE obtains
    the writer reservation and returns current admission facts atomically.  The
    caller must expire/reload its ORM state after this call.  ``Run`` remains a
    temporary compatibility input for command handlers that also protect their
    task evidence with a conditional write.
    """
    run_id = run.id if isinstance(run, Run) else run
    reserved = await session.execute(
        update(RunModel)
        .where(RunModel.id == run_id, RunModel.execution_mode == "legacy")
        .values(updated_at=RunModel.updated_at)
        .returning(RunModel.status, RunModel.current_step_index)
    )
    row = reserved.one_or_none()
    if row is None:
        raise InvalidTransitionError("graph or missing run", action.value)
    status = RunStatus(str(row.status))
    decision = decide_legacy_task_run_admission(status, action)
    if not decision.accepted:
        raise InvalidTransitionError(status.value, decision.reason or action.value)
    return LegacyTaskRunReservation(
        status=status,
        current_step_index=int(row.current_step_index),
    )
