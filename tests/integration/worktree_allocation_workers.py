"""Child-process entry points for concurrent worktree allocation tests.

Each spawned child imports this module, so it imports only the Git package.
"""

from __future__ import annotations

import json
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orchestrator.git import WorktreeManager


@dataclass(frozen=True)
class Allocation:
    """One of two allocations that see the same next free name before either takes it."""

    case: str
    repo: Path
    worktrees: Path
    run_id: str
    operation: str
    both_scanned: Any


def allocate_after_shared_scans(allocations: list[Allocation], results: Any) -> None:
    """Synchronize only after each real manager has observed the next name."""
    for allocation in allocations:
        scanned: list[int] = []

        class BarrierManager(WorktreeManager):
            def _next_counter(self) -> int:
                counter = super()._next_counter()
                scanned.append(counter)
                if len(scanned) == 1:
                    allocation.both_scanned.wait(30)
                return counter

        try:
            manager = BarrierManager(allocation.repo, allocation.worktrees)
            run_id = allocation.run_id
            create = allocation.operation == "create"
            info = manager.create(run_id) if create else manager.ensure_exists(run_id)
            manifest = json.loads((info.path / ".worktree-manifest.json").read_text())
            settings = json.loads((info.path / ".claude" / "settings.local.json").read_text())
            outcome = (run_id, scanned[0], str(info.path), info.branch, manifest, settings)
            results.put((allocation.case, outcome, None))
        except BaseException:
            results.put((allocation.case, None, traceback.format_exc()))


def hold_setups(setups: list[tuple[Path, Path, str, str]], held: Any) -> None:
    """Bring each checkout to its stage and hold it there until this process is killed."""

    def hold(repo: Path, worktrees: Path, run_id: str, stage: str) -> None:
        def reached(current: str) -> None:
            if current == stage:
                held.release()
                threading.Event().wait()

        class HeldManager(WorktreeManager):
            proofs_written = 0

            def _write_manifest(self, *args: Any, **kwargs: Any) -> None:
                reached("no_manifest")
                super()._write_manifest(*args, **kwargs)

            def _write_pending_record(self, path: Path, value: str, *, exclusive: bool) -> None:
                super()._write_pending_record(path, value, exclusive=exclusive)
                if path.parent.name == ".orchestrator-pending":
                    self.proofs_written += 1
                    reached({1: "first_proof", 2: "update_proof"}.get(self.proofs_written, ""))

            def _unlink_pending_record(self, path: Path) -> None:
                super()._unlink_pending_record(path)
                if path.parent.name == "orchestrator-locks":
                    reached("marker_removed")

        HeldManager(repo, worktrees).ensure_exists(run_id)

    for setup in setups:
        threading.Thread(target=hold, args=setup).start()
