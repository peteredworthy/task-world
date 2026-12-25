"""Child-process entry points for concurrent worktree allocation tests.

Each spawned child imports this module, so it imports only the Git package.
"""

from __future__ import annotations

import json
import threading
import traceback
from pathlib import Path
from typing import Any

from orchestrator.git import WorktreeManager


def allocate_after_shared_scan(
    repo: str,
    worktrees: str,
    run_id: str,
    operation: str,
    arrived: Any,
    release: Any,
    results: Any,
) -> None:
    """Synchronize only after each real manager has observed the next name."""

    class BarrierManager(WorktreeManager):
        first_scan = True

        def _next_counter(self) -> int:
            counter = super()._next_counter()
            if self.first_scan:
                self.first_scan = False
                arrived.put((run_id, counter))
                if not release.wait(30):
                    raise AssertionError("allocation barrier was not released")
            return counter

    try:
        manager = BarrierManager(Path(repo), Path(worktrees))
        info = manager.create(run_id) if operation == "create" else manager.ensure_exists(run_id)
        manifest = json.loads((info.path / ".worktree-manifest.json").read_text())
        settings = json.loads((info.path / ".claude" / "settings.local.json").read_text())
        results.put((run_id, str(info.path), info.branch, manifest, settings, None))
    except BaseException:
        results.put((run_id, None, None, None, None, traceback.format_exc()))


def same_run_worker(
    repo: str,
    worktrees: str,
    first: bool,
    started: Any,
    manifest_blocked: Any,
    release: Any,
    results: Any,
) -> None:
    class PausedSetupManager(WorktreeManager):
        def _write_manifest(self, *args: Any, **kwargs: Any) -> None:
            if first:
                manifest_blocked.set()
                if not release.wait(30):
                    raise AssertionError("setup barrier was not released")
            super()._write_manifest(*args, **kwargs)

    try:
        manager = PausedSetupManager(Path(repo), Path(worktrees))
        started.set()
        info = manager.ensure_exists("shared-run")
        manifest = json.loads((info.path / ".worktree-manifest.json").read_text())
        results.put((str(info.path), info.created, manifest, None))
    except BaseException:
        results.put((None, None, None, traceback.format_exc()))


def write_between_inventory_and_quarantine(path: str, ready: Any, written: Any) -> None:
    if not ready.wait(20):
        raise AssertionError("inventory barrier not reached")
    (Path(path) / "late-user-work.txt").write_text("preserve the racing write\n")
    written.set()


def interrupt_proof_transition(repo: str, worktrees: str, stage: str, ready: Any) -> None:
    class InterruptedManager(WorktreeManager):
        proofs_written = 0

        def _write_pending_record(self, path: Path, value: str, *, exclusive: bool) -> None:
            super()._write_pending_record(path, value, exclusive=exclusive)
            if path.parent.name == ".orchestrator-pending":
                self.proofs_written += 1
                if (stage == "first_proof" and self.proofs_written == 1) or (
                    stage == "update_proof" and self.proofs_written == 2
                ):
                    ready.set()
                    threading.Event().wait(30)

        def _unlink_pending_record(self, path: Path) -> None:
            super()._unlink_pending_record(path)
            if stage == "marker_removed" and path.parent.name == "orchestrator-locks":
                ready.set()
                threading.Event().wait(30)

    InterruptedManager(Path(repo), Path(worktrees)).ensure_exists("interrupted-proof")
