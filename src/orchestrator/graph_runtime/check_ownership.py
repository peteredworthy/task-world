"""Durable ownership of a check checkout and each supervised command."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Literal

from orchestrator.graph_runtime.errors import WorktreeSettlementError
from orchestrator.graph_runtime.owned_workspace_paths import owned_workspace_paths
from orchestrator.graph_runtime.process_ownership import (
    RunnerProcessIdentity,
    read_runner_process_identity,
)
from orchestrator.graph_runtime.semantic_workspace_ownership import SemanticWorkspaceOwnership
from orchestrator.workflow import GraphCheckProcessObserved, GraphCheckWorkspaceObserved


def check_ownership_id(execution_id: str) -> str:
    """Use one canonical owner slot per execution across all deliveries."""
    return hashlib.sha256(execution_id.encode()).hexdigest()


def check_workspace_paths(
    event: GraphCheckWorkspaceObserved, source_worktree: Path
) -> tuple[Path, Path]:
    if event.source_worktree != str(source_worktree.resolve()):
        raise WorktreeSettlementError("check workspace has a conflicting source worktree")
    if event.workspace_root == event.checkout == event.source_worktree:
        return source_worktree.resolve(), source_worktree.resolve()
    return owned_workspace_paths(
        event.workspace_root, event.checkout, ownership_id=event.ownership_id, kind="check"
    )


def _check_group_gone(group: int) -> bool:
    """Only a missing process group proves that its checkout can be released."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return True
    return False


def require_check_process_settled(event: GraphCheckWorkspaceObserved) -> None:
    process = event.process
    if process is None or process.state == "settled":
        return
    group = process.process_group_id
    if (
        process.state == "intent"
        or group is None
        or process.process_create_time is None
        or process.process_command_sha256 is None
    ):
        raise WorktreeSettlementError(
            f"check launch at {event.checkout} has unconfirmed supervisor identity; "
            "the workspace remains reserved"
        )
    try:
        if _check_group_gone(group):
            return
    except OSError as exc:
        raise WorktreeSettlementError(
            f"cannot inspect check process group {group} at {event.checkout}; "
            "the workspace remains reserved"
        ) from exc
    raise WorktreeSettlementError(
        f"check {process.source} process group {group} is still present at {event.checkout}; "
        "the workspace remains reserved"
    )


class CheckWorkspaceOwnership(SemanticWorkspaceOwnership):
    """Bind checkout and command transitions to a single execution's durable slot."""

    def new_ownership_id(self) -> str:
        return check_ownership_id(self._execution_id)

    async def claim(self, source_worktree: Path, root: Path | None) -> None:
        source = source_worktree.resolve()
        await self._record(
            GraphCheckWorkspaceObserved(
                timestamp=self._now(),
                run_id=self._run_id,
                node_id=self._node_id,
                execution_id=self._execution_id,
                lease_id=self._lease_id,
                lease_generation=self._lease_generation,
                ownership_id=self.new_ownership_id(),
                state="workspace_preparing" if root is not None else "workspace_ready",
                workspace_root=str(root if root is not None else source),
                checkout=str(root / "snapshot" if root is not None else source),
                source_worktree=str(source),
            ),
            require_absent=True,
        )

    async def verification_preparing(self) -> None:
        await self._transition("workspace_ready", "workspace_preparing")

    async def preparation_unconfirmed(self, reason: str) -> None:
        event = self.receipt
        if not await self._record(
            event.model_copy(
                update={
                    "timestamp": self._now(),
                    "state": "workspace_preparing",
                    "reason": reason,
                    "operator_attention_required": True,
                }
            ),
            expected=event,
        ):
            raise WorktreeSettlementError("check workspace owner changed during preparation")

    @property
    def receipt(self) -> GraphCheckWorkspaceObserved:
        if not isinstance(self._current, GraphCheckWorkspaceObserved):
            raise WorktreeSettlementError("check workspace has no durable owner")
        return self._current

    async def intent(
        self,
        *,
        argv: list[str],
        source: Literal["check", "dependency"],
        timeout_seconds: float,
        cwd: Path,
    ) -> None:
        event = self.receipt
        if event.state != "workspace_ready" or (
            event.process is not None and event.process.state != "settled"
        ):
            raise WorktreeSettlementError("previous check command has not settled")
        checkout = Path(event.checkout)
        cwd = cwd.resolve()
        if not cwd.is_relative_to(checkout):
            raise WorktreeSettlementError("check command directory escaped its owned checkout")
        await self._observe(
            GraphCheckProcessObserved(
                state="intent",
                source=source,
                argv_sha256=hashlib.sha256(json.dumps(argv).encode()).hexdigest(),
                cwd=str(cwd),
                timeout_seconds=timeout_seconds,
            )
        )

    async def started(self, pid: int) -> None:
        process = self.receipt.process
        if process is None or process.state != "intent":
            raise WorktreeSettlementError("check supervisor has no durable launch intent")
        identity = await asyncio.to_thread(read_runner_process_identity, pid)
        if identity is None:
            raise WorktreeSettlementError(f"cannot inspect check supervisor identity (pid={pid})")
        await self._observe(
            process.model_copy(
                update={
                    "state": "started",
                    "process_group_id": identity.pid,
                    "process_create_time": identity.create_time,
                    "process_command_sha256": identity.command_sha256,
                }
            )
        )

    async def cleanup_denied(self, reason: str) -> None:
        process = self.receipt.process
        if process is None or process.state != "started":
            raise WorktreeSettlementError("check cleanup denial has no durable process identity")
        await self._observe(process.model_copy(update={"state": "cleanup_denied"}), reason)

    async def wait_for_supervisor_exit(self) -> None:
        """Let a known check finish within its original timeout after a restart.

        The caller still has to prove that the whole group is gone. Never
        signal an inherited PID or treat an uninspectable owner as settled.
        """
        event = self.receipt
        process = event.process
        if (
            event.state != "workspace_ready"
            or process is None
            or process.state != "started"
            or process.process_group_id is None
            or process.process_create_time is None
            or process.process_command_sha256 is None
        ):
            return
        expected = RunnerProcessIdentity(
            process.process_group_id, process.process_create_time, process.process_command_sha256
        )
        deadline = expected.create_time + process.timeout_seconds
        if (
            self._now().timestamp() >= deadline
            or await asyncio.to_thread(read_runner_process_identity, expected.pid) != expected
        ):
            return
        waiting = event.model_copy(
            update={
                "timestamp": self._now(),
                "reason": f"Waiting for check process group {expected.pid} to exit before retry",
                "operator_attention_required": False,
            }
        )
        if not await self._record(waiting, expected=event):
            raise WorktreeSettlementError("check workspace owner changed before restart wait")
        # A supervisor can lose its live identity before the OS reaps its group.
        # Use the same positive exit evidence as checkout cleanup.
        remaining = deadline - self._now().timestamp()
        try:
            async with asyncio.timeout(min(remaining, process.timeout_seconds)):
                while True:
                    try:
                        if _check_group_gone(expected.pid):
                            return
                    except PermissionError:
                        # macOS can report EPERM for an unreaped group.
                        # Keep the checkout reserved while waiting for exit.
                        pass
                    await asyncio.sleep(0.1)
        except (TimeoutError, OSError):
            # The caller still has to prove exit before releasing the checkout.
            return

    async def process_settled(self) -> None:
        process = self.receipt.process
        if process is not None and process.state != "settled":
            await self._observe(process.model_copy(update={"state": "settled"}))

    async def _observe(self, process: GraphCheckProcessObserved, reason: str | None = None) -> None:
        event = self.receipt
        if not await self._record(
            event.model_copy(
                update={
                    "timestamp": self._now(),
                    "process": process,
                    "reason": reason[:1000] if reason else None,
                    "operator_attention_required": reason is not None,
                }
            ),
            expected=event,
        ):
            raise WorktreeSettlementError(
                "check workspace owner changed during process observation"
            )
