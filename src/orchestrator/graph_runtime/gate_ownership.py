"""Durable ownership facts for physical submission-gate workspaces."""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.db import (
    ConcurrencyConflictError,
    EventV2Model,
    is_retriable_sqlite_write_conflict,
)
from orchestrator.graph_runtime.errors import ProcessQuiescenceError
from orchestrator.graph_runtime.owned_workspace_paths import owned_workspace_paths
from orchestrator.graph_runtime.process_ownership import read_runner_process_identity
from orchestrator.workflow import GraphSubmissionGateAudited


class GateOwnershipEvidence(BaseModel):
    """One bounded durable observation of a gate command and its checkout."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    ownership_id: str = Field(min_length=1, max_length=64)
    phase: Literal["baseline", "submission"]
    state: Literal[
        "workspace_preparing",
        "workspace_ready",
        "intent",
        "started",
        "cleanup_denied",
        "process_settled",
        "workspace_cleanup",
        "workspace_settled",
    ]
    command: str = Field(min_length=1, max_length=8192)
    command_source: str = Field(min_length=1, max_length=128)
    timeout_seconds: float = Field(gt=0, le=3600)
    workspace_root: str = Field(min_length=1, max_length=4096)
    checkout: str = Field(min_length=1, max_length=4096)
    pid: int | None = Field(default=None, gt=0)
    process_create_time: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    process_command_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    process_group_id: int | None = Field(default=None, gt=0)
    reason: str | None = Field(default=None, max_length=1000)
    operator_attention_required: bool = False


GateEvidenceWriter = Callable[[GateOwnershipEvidence], Awaitable[None]]


class GateOwnership:
    """Sequence process facts around a held gate workspace and startup barrier."""

    def __init__(
        self,
        *,
        phase: Literal["baseline", "submission"],
        write: GateEvidenceWriter,
        initial: GateOwnershipEvidence | None = None,
    ):
        self._phase: Literal["baseline", "submission"] = phase
        self._write = write
        self._current = initial

    async def _record(self, evidence: GateOwnershipEvidence) -> None:
        # A cancellation during an SQL commit cannot abandon the in-flight
        # receipt and then release the startup barrier or workspace owner.
        async def persist() -> None:
            while True:
                try:
                    await self._write(evidence)
                    return
                except (ConcurrencyConflictError, OperationalError) as exc:
                    cause = exc.__cause__ if isinstance(exc, ConcurrencyConflictError) else exc
                    if not isinstance(cause, Exception) or not is_retriable_sqlite_write_conflict(
                        cause
                    ):
                        raise
                    await asyncio.sleep(0.1)

        task = asyncio.create_task(persist())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
            self._current = evidence
            raise
        self._current = evidence

    async def workspace_preparing(
        self,
        *,
        command: str,
        source: str,
        timeout_seconds: float,
        checkout: Path,
        ownership_id: str | None = None,
    ) -> None:
        await self._record(
            GateOwnershipEvidence(
                ownership_id=ownership_id if ownership_id is not None else self.new_ownership_id(),
                phase=self._phase,
                state="workspace_preparing",
                command=command,
                command_source=source,
                timeout_seconds=timeout_seconds,
                workspace_root=str(checkout.parent),
                checkout=str(checkout),
                reason="Gate workspace preparation has started and has not yet settled.",
            )
        )

    def new_ownership_id(self) -> str:
        return uuid4().hex

    def require_workspace(self, root: Path, checkout: Path) -> None:
        if self._current is None:
            raise ProcessQuiescenceError("gate workspace has no durable owner")
        owned_root, owned_checkout = gate_workspace_from_evidence(self._current)
        if root.resolve() != owned_root or checkout.resolve() != owned_checkout:
            raise ProcessQuiescenceError("durable gate workspace identity is invalid")

    async def workspace_ready(self) -> None:
        if self._current is None or self._current.state != "workspace_preparing":
            raise ProcessQuiescenceError("gate workspace has no durable preparation intent")
        await self._record(
            self._current.model_copy(update={"state": "workspace_ready", "reason": None})
        )

    async def workspace_preparation_failed_cleaned(self) -> None:
        """Record cleanup when no Git worktree operation was launched."""
        if self._current is None or self._current.state != "workspace_preparing":
            raise ProcessQuiescenceError("gate workspace has no durable preparation intent")
        await self._record(
            self._current.model_copy(
                update={
                    "state": "workspace_settled",
                    "reason": "Gate workspace preparation failed and cleanup completed.",
                    "operator_attention_required": False,
                }
            )
        )

    async def workspace_preparation_unconfirmed(self, reason: str) -> None:
        """Retain ownership when a failed Git operation may have spawned helpers."""
        if self._current is None or self._current.state not in {
            "workspace_preparing",
            "workspace_ready",
        }:
            raise ProcessQuiescenceError("gate workspace has no durable preparation intent")
        await self._record(
            self._current.model_copy(
                update={
                    "state": "workspace_preparing",
                    "operator_attention_required": True,
                    "reason": (
                        f"Gate workspace preparation failed; Git or hook process "
                        f"quiescence is unconfirmed: {reason}"
                    )[:1000],
                }
            )
        )

    async def intent(
        self, *, command: str, source: str, timeout_seconds: float, checkout: Path
    ) -> None:
        if self._current is None or self._current.state not in {
            "workspace_ready",
            "process_settled",
        }:
            raise ProcessQuiescenceError("gate command has no settled workspace preparation")
        if str(checkout) != self._current.checkout:
            raise ProcessQuiescenceError("gate command workspace does not match its intent")
        await self._record(
            self._current.model_copy(
                update={
                    "state": "intent",
                    "command": command,
                    "command_source": source,
                    "timeout_seconds": timeout_seconds,
                    "pid": None,
                    "process_create_time": None,
                    "process_command_sha256": None,
                    "process_group_id": None,
                    "reason": None,
                }
            )
        )

    async def started(self, pid: int) -> None:
        if self._current is None or self._current.state != "intent":
            raise ProcessQuiescenceError("gate process has no durable launch intent")
        identity = await asyncio.to_thread(read_runner_process_identity, pid)
        if identity is None:
            raise ProcessQuiescenceError(f"cannot inspect gate supervisor identity (pid={pid})")
        await self._record(
            self._current.model_copy(
                update={
                    "state": "started",
                    "pid": identity.pid,
                    "process_create_time": identity.create_time,
                    "process_command_sha256": identity.command_sha256,
                    "process_group_id": identity.pid,
                }
            )
        )

    async def cleanup_denied(self, reason: str) -> None:
        if self._current is None or self._current.state not in {"started", "cleanup_denied"}:
            raise ProcessQuiescenceError("gate cleanup denial has no durable process identity")
        await self._record(
            self._current.model_copy(
                update={
                    "state": "cleanup_denied",
                    "reason": reason[:1000],
                    "operator_attention_required": True,
                }
            )
        )

    async def process_settled(self) -> None:
        if self._current is not None:
            await self._record(
                self._current.model_copy(
                    update={"state": "process_settled", "operator_attention_required": False}
                )
            )

    async def workspace_cleanup(self) -> None:
        if self._current is None or self._current.state not in {
            "workspace_ready",
            "process_settled",
        }:
            raise ProcessQuiescenceError("gate workspace process settlement is unconfirmed")
        await self._record(
            self._current.model_copy(
                update={
                    "state": "workspace_cleanup",
                    "reason": "Gate workspace cleanup has started and has not yet settled.",
                    "operator_attention_required": False,
                }
            )
        )

    async def workspace_cleanup_unconfirmed(self, reason: str) -> None:
        """Expose a cleanup failure without inventing physical settlement."""
        if self._current is None or self._current.state != "workspace_cleanup":
            raise ProcessQuiescenceError("gate workspace cleanup was not durably requested")
        await self._record(
            self._current.model_copy(
                update={
                    "reason": f"Gate workspace cleanup is unconfirmed: {reason}"[:1000],
                    "operator_attention_required": True,
                }
            )
        )

    async def workspace_settled(self) -> None:
        if self._current is None or self._current.state != "workspace_cleanup":
            raise ProcessQuiescenceError("gate workspace cleanup was not durably requested")
        await self._record(
            self._current.model_copy(
                update={
                    "state": "workspace_settled",
                    "reason": None,
                    "operator_attention_required": False,
                }
            )
        )


async def latest_gate_ownership(
    session_factory: async_sessionmaker[AsyncSession], *, run_id: str, execution_id: str
) -> tuple[GraphSubmissionGateAudited, GateOwnershipEvidence] | None:
    """Read canonical gate ownership, never relying on a disposable read model."""
    async with session_factory() as session:
        row = await session.scalar(
            select(EventV2Model)
            .where(
                EventV2Model.aggregate_id == run_id,
                EventV2Model.event_type == "graph_submission_gate_audited",
                func.json_extract(EventV2Model.payload, "$.execution_id") == execution_id,
                func.json_extract(EventV2Model.payload, "$.phase") == "gate_ownership",
            )
            .order_by(EventV2Model.position.desc())
            .limit(1)
        )
    if row is None:
        return None
    event = GraphSubmissionGateAudited.model_validate_json(row.payload)
    return event, GateOwnershipEvidence.model_validate(event.report)


def gate_workspace_from_evidence(evidence: GateOwnershipEvidence) -> tuple[Path, Path]:
    """Refuse to clean paths that are not the exact disposable gate workspace."""
    return owned_workspace_paths(
        evidence.workspace_root, evidence.checkout, ownership_id=evidence.ownership_id, kind="gate"
    )


def ensure_gate_process_group_gone(evidence: GateOwnershipEvidence) -> None:
    """Do not signal a potentially reused group; refuse until it is gone."""
    if evidence.state in {"workspace_ready", "intent", "process_settled", "workspace_settled"}:
        return
    if evidence.state in {"workspace_preparing", "workspace_cleanup"}:
        raise ProcessQuiescenceError(
            f"gate workspace {evidence.state} was interrupted before its Git operation "
            f"settled at {evidence.checkout}; inspect the associated Git and hook processes "
            f"before attempting any manual recovery; the workspace remains reserved. "
            f"{evidence.reason or ''}"
        )
    if evidence.process_group_id is None:
        raise ProcessQuiescenceError(
            "gate launch was interrupted before its supervisor identity was recorded; "
            "the workspace remains reserved"
        )
    try:
        os.killpg(evidence.process_group_id, 0)
    except ProcessLookupError:
        return
    except PermissionError as exc:
        raise ProcessQuiescenceError(
            f"cannot inspect gate process group {evidence.process_group_id}; "
            "the workspace remains reserved"
        ) from exc
    raise ProcessQuiescenceError(
        f"gate process group {evidence.process_group_id} is still present; "
        f"{evidence.command_source} command "
        f"{hashlib.sha256(evidence.command.encode('utf-8')).hexdigest()} "
        f"has a {evidence.timeout_seconds:g}s timeout; the workspace remains reserved"
    )
