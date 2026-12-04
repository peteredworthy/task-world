"""Real-process proof of centralized worktree allocation and readiness."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
import multiprocessing
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

import pytest

from orchestrator.git import (
    WorktreeError,
    WorktreeManager,
    get_worktree_preparation_lock_path,
    open_process_lock_file,
)
from orchestrator.workflow import WorktreeMutationCoordinator

pytestmark = pytest.mark.graph_qualification


def _allocate_after_shared_scan(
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


def _same_run_worker(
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


def _join_processes(processes: list[Any], release: Any) -> None:
    release.set()
    for process in processes:
        process.join(45)
        if process.is_alive():
            process.terminate()
            process.join(10)
        assert process.exitcode == 0


def _assert_distinct_allocations(repos: tuple[Path, Path], worktrees: Path) -> None:
    context = multiprocessing.get_context("spawn")
    arrived = context.Queue()
    results = context.Queue()
    release = context.Event()
    processes = [
        context.Process(
            target=_allocate_after_shared_scan,
            args=(str(repo), str(worktrees), run_id, operation, arrived, release, results),
        )
        for repo, run_id, operation in zip(
            repos, ("first", "second"), ("create", "ensure"), strict=True
        )
    ]
    try:
        for process in processes:
            process.start()
        observed = [arrived.get(timeout=30), arrived.get(timeout=30)]
        assert {number for _, number in observed} == {1}
        release.set()
        outcomes = [results.get(timeout=90), results.get(timeout=90)]
    finally:
        _join_processes(processes, release)
    assert all(outcome[-1] is None for outcome in outcomes), outcomes
    assert {Path(outcome[1]).name for outcome in outcomes} == {"r1", "r2"}
    for run_id, path, branch, manifest, settings, _ in outcomes:
        assert branch == f"orchestrator/run-{run_id}"
        assert manifest["run_id"] == run_id
        assert manifest["branch"] == branch
        assert manifest["worktree_name"] == Path(path).name
        assert manifest["assigned_port"] == 9000 + manifest["worktree_number"]
        assert Path(path, ".git").is_file()
        assert Path(path, "README.md").read_text() == "# Test\n"
        assert settings["sandbox"]["enabled"] is True


def test_distinct_repositories_allocate_unique_worktrees_across_processes(
    tmp_path: Path, _base_repo: Path
) -> None:
    first = tmp_path / "first-repo"
    second = tmp_path / "second-repo"
    shutil.copytree(_base_repo, first)
    shutil.copytree(_base_repo, second)
    _assert_distinct_allocations((first, second), tmp_path / "worktrees")


def test_same_repository_distinct_runs_allocate_unique_worktrees_across_processes(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    _assert_distinct_allocations((repo, repo), tmp_path / "worktrees")


def test_concurrent_first_opens_share_the_same_repository_lock(tmp_path: Path) -> None:
    ready = threading.Barrier(2)

    def open_together(lock: Path) -> int:
        ready.wait(timeout=10)
        descriptor = open_process_lock_file(lock, create_parent=True)
        try:
            return os.fstat(descriptor).st_ino
        finally:
            os.close(descriptor)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for number in range(32):
            lock = tmp_path / "locks" / f"repo-{number}.lock"
            first = pool.submit(open_together, lock)
            second = pool.submit(open_together, lock)
            assert first.result() == second.result() == lock.stat().st_ino


def test_bare_repository_keeps_one_common_directory_identity(
    tmp_path: Path, _base_repo: Path
) -> None:
    bare = tmp_path / "bare.git"
    subprocess.run(
        ["git", "clone", "--bare", str(_base_repo), str(bare)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    lock = get_worktree_preparation_lock_path(bare, "bare-run")
    assert lock is not None and lock.parent.parent == bare.resolve()
    manager = WorktreeManager(bare, tmp_path / "worktrees")
    created = manager.ensure_exists("bare-run")
    assert (
        json.loads((created.path / ".worktree-manifest.json").read_text())["run_id"] == "bare-run"
    )
    assert get_worktree_preparation_lock_path(created.path, "bare-run") == lock
    assert not (bare / ".git").exists()
    assert manager.ensure_exists("bare-run").path == created.path


def _assert_checkout_mutation_ownership(
    tmp_path: Path, _base_repo: Path, remove_checkout: bool
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    checkout = WorktreeManager(repo, tmp_path / "worktrees").ensure_exists("mutation-run").path
    alias = tmp_path / "checkout-alias"
    alias.symlink_to(checkout, target_is_directory=True)
    for name in ("tmp-a", "tmp-b"):
        (tmp_path / name).mkdir()
    ready, attempted, entered, release = (
        tmp_path / name for name in ("ready", "attempted", "entered", "release")
    )
    probe = tmp_path / "mutation_probe.py"
    probe.write_text("""import asyncio, subprocess, sys
from pathlib import Path
from orchestrator.workflow import WorktreeMutationCoordinator

checkout, ready, attempted, entered, release, first, repo, remove = sys.argv[1:]
async def main():
    if first != "yes":
        Path(attempted).touch()
    async def operation():
        if first == "yes":
            if remove == "yes":
                subprocess.run(["git", "worktree", "remove", "--force", checkout], cwd=repo,
                               check=True, capture_output=True)
            Path(ready).touch()
            while not Path(release).exists():
                await asyncio.sleep(0.01)
        else:
            Path(entered).touch()
    await WorktreeMutationCoordinator().run(checkout, operation)
asyncio.run(main())
""")

    def launch(path: Path, first: bool) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["TMPDIR"] = str(tmp_path / ("tmp-a" if first else "tmp-b"))
        return subprocess.Popen(
            [
                sys.executable,
                str(probe),
                str(path),
                str(ready),
                str(attempted),
                str(entered),
                str(release),
                "yes" if first else "no",
                str(repo),
                "yes" if remove_checkout else "no",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def wait_for_file(path: Path) -> None:
        deadline = time.monotonic() + 20
        while not path.exists():
            if time.monotonic() >= deadline:
                raise AssertionError(f"timed out waiting for {path.name}")
            time.sleep(0.01)

    first = launch(checkout, True)
    second = None
    try:
        wait_for_file(ready)
        second = launch(alias, False)
        wait_for_file(attempted)
        deadline = time.monotonic() + 1
        while not entered.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not entered.exists(), "separate TMPDIRs allowed concurrent checkout mutations"
        release.touch()
        assert first.communicate(timeout=20) == ("", "")
        assert second.communicate(timeout=20) == ("", "")
        assert first.returncode == second.returncode == 0
        assert entered.exists()
    finally:
        release.touch()
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate(timeout=10)


def test_checkout_mutation_ownership_is_shared_across_tmpdirs(
    tmp_path: Path, _base_repo: Path
) -> None:
    _assert_checkout_mutation_ownership(tmp_path, _base_repo, False)


def test_checkout_mutation_owner_survives_checkout_removal(
    tmp_path: Path, _base_repo: Path
) -> None:
    _assert_checkout_mutation_ownership(tmp_path, _base_repo, True)


def test_same_run_waits_for_initial_worktree_metadata_across_processes(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    context = multiprocessing.get_context("spawn")
    first_started = context.Event()
    second_started = context.Event()
    blocked = context.Event()
    release = context.Event()
    results = context.Queue()
    processes = [
        context.Process(
            target=_same_run_worker,
            args=(
                str(repo),
                str(tmp_path / "worktrees"),
                True,
                first_started,
                blocked,
                release,
                results,
            ),
        ),
        context.Process(
            target=_same_run_worker,
            args=(
                str(repo),
                str(tmp_path / "worktrees"),
                False,
                second_started,
                blocked,
                release,
                results,
            ),
        ),
    ]
    try:
        processes[0].start()
        assert first_started.wait(30)
        assert blocked.wait(30)
        processes[1].start()
        assert second_started.wait(30)
        try:
            early = results.get(timeout=2)
        except queue.Empty:
            early = None
        assert early is None, f"same-run reuse escaped before setup completed: {early}"
        release.set()
        outcomes = [results.get(timeout=90), results.get(timeout=90)]
    finally:
        _join_processes(processes, release)
    assert all(outcome[-1] is None for outcome in outcomes), outcomes
    assert outcomes[0][0] == outcomes[1][0]
    assert sorted(outcome[1] for outcome in outcomes) == [False, True]
    assert all(outcome[2]["run_id"] == "shared-run" for outcome in outcomes)


def _assert_failed_setup_is_cleaned_before_retry(
    tmp_path: Path, _base_repo: Path, operation: str
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    worktrees = tmp_path / "worktrees"

    class FailingSetupManager(WorktreeManager):
        def _write_manifest(self, *args: Any, **kwargs: Any) -> None:
            raise OSError("real setup failure")

    manager = FailingSetupManager(repo, worktrees)
    with pytest.raises(OSError, match="real setup failure"):
        if operation == "create":
            manager.create("failed-setup")
        else:
            manager.ensure_exists("failed-setup")
    retry = WorktreeManager(repo, worktrees).ensure_exists("failed-setup")
    assert retry.created is True
    assert json.loads((retry.path / ".worktree-manifest.json").read_text())["run_id"] == (
        "failed-setup"
    )
    assert len(WorktreeManager(repo, worktrees).list()) == 1


def test_failed_create_setup_is_cleaned_before_retry(tmp_path: Path, _base_repo: Path) -> None:
    _assert_failed_setup_is_cleaned_before_retry(tmp_path, _base_repo, "create")


def test_failed_ensure_setup_is_cleaned_before_retry(tmp_path: Path, _base_repo: Path) -> None:
    _assert_failed_setup_is_cleaned_before_retry(tmp_path, _base_repo, "ensure")


def test_transient_failure_after_manifest_allows_retry(tmp_path: Path, _base_repo: Path) -> None:
    repo, worktrees = tmp_path / "repo", tmp_path / "worktrees"
    shutil.copytree(_base_repo, repo)

    class FailingSettingsManager(WorktreeManager):
        def _write_sandbox_settings(self, worktree_path: Path) -> None:
            raise OSError("transient settings failure")

    with pytest.raises(OSError, match="transient settings failure"):
        FailingSettingsManager(repo, worktrees).ensure_exists("partial-metadata")
    recovered = WorktreeManager(repo, worktrees).ensure_exists("partial-metadata")
    assert recovered.created
    assert (recovered.path / ".worktree-manifest.json").is_file()
    assert (recovered.path / ".claude/settings.local.json").is_file()
    saved = list((worktrees / ".orchestrator-quarantine").glob("*/.worktree-manifest.json"))
    assert len(saved) == 1, "the interrupted checkout must remain available for inspection"


def test_interrupted_offline_uv_environment_is_preserved_and_recreated(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo, worktrees = tmp_path / "repo", tmp_path / "worktrees"
    shutil.copytree(_base_repo, repo)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "recovery-probe"\nversion = "0.0.1"\nrequires-python = ">=3.12"\n'
    )
    (repo / ".gitignore").write_text(".venv/\n")
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"UV_PROJECT_ENVIRONMENT", "UV_NO_SYNC", "VIRTUAL_ENV"}
    }
    env.update({"UV_CACHE_DIR": str(tmp_path / "uv-cache"), "UV_OFFLINE": "1"})
    subprocess.run(["uv", "lock", "--offline"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "add", "pyproject.toml", "uv.lock", ".gitignore"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "Add Python project",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    class OfflineManager(WorktreeManager):
        @staticmethod
        def _create_worktree_venv(worktree_path: Path) -> None:
            subprocess.run(
                ["uv", "sync", "--frozen", "--offline"],
                cwd=worktree_path,
                env=env,
                check=True,
                capture_output=True,
            )

    class FailingManifestManager(OfflineManager):
        def _write_manifest(self, *args: Any, **kwargs: Any) -> None:
            raise OSError("interrupted after uv sync")

    with pytest.raises(OSError, match="interrupted after uv sync"):
        FailingManifestManager(repo, worktrees).ensure_exists("python-project")
    recovered = OfflineManager(repo, worktrees).ensure_exists("python-project")
    assert recovered.created and (recovered.path / ".venv/pyvenv.cfg").is_file()
    saved = list((worktrees / ".orchestrator-quarantine").glob("*/.venv/pyvenv.cfg"))
    assert len(saved) == 1


def test_pending_venv_symlink_is_not_followed(tmp_path: Path, _base_repo: Path) -> None:
    repo, worktrees = tmp_path / "repo", tmp_path / "worktrees"
    shutil.copytree(_base_repo, repo)
    manager = WorktreeManager(repo, worktrees)
    pending = manager.ensure_exists("venv-link", defer_completion=True)
    target = tmp_path / "target"
    target.mkdir()
    (target / "data").write_text("preserve\n")
    (pending.path / ".venv").symlink_to(target, target_is_directory=True)
    with pytest.raises(WorktreeError, match="symlink"):
        manager.ensure_exists("venv-link")
    assert (target / "data").read_text() == "preserve\n"


def test_process_death_during_setup_is_recovered_before_reuse(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    worktrees = tmp_path / "worktrees"
    context = multiprocessing.get_context("spawn")
    started, blocked, release = context.Event(), context.Event(), context.Event()
    results = context.Queue()
    process = context.Process(
        target=_same_run_worker,
        args=(str(repo), str(worktrees), True, started, blocked, release, results),
    )
    process.start()
    try:
        assert started.wait(30)
        assert blocked.wait(30)
    finally:
        process.terminate()
        process.join(10)
    assert process.exitcode is not None and process.exitcode != 0
    manager = WorktreeManager(repo, worktrees)
    recovered = manager.ensure_exists("shared-run")
    assert recovered.created is True
    assert json.loads((recovered.path / ".worktree-manifest.json").read_text())["run_id"] == (
        "shared-run"
    )
    assert len(manager.list()) == 1


def _assert_pending_user_work_is_preserved(tmp_path: Path, _base_repo: Path, change: str) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    worktrees = tmp_path / "worktrees"
    context = multiprocessing.get_context("spawn")
    started, blocked, release, results = (
        context.Event(),
        context.Event(),
        context.Event(),
        context.Queue(),
    )
    process = context.Process(
        target=_same_run_worker,
        args=(str(repo), str(worktrees), True, started, blocked, release, results),
    )
    process.start()
    try:
        assert started.wait(20) and blocked.wait(20)
    finally:
        process.terminate()
        process.join(10)
    manager = WorktreeManager(repo, worktrees)
    original = manager.list()[0]
    if change == "untracked":
        target = original.path / "user-data.txt"
        target.write_text("keep user data\n")
    elif change == "ignored":
        with (repo / ".git/info/exclude").open("a") as exclude:
            exclude.write("user-data.txt\n")
        target = original.path / "user-data.txt"
        target.write_text("keep user data\n")
    else:
        target = original.path / "README.md"
        target.write_text("keep user data\n")
        if change == "commit":
            subprocess.run(["git", "add", "README.md"], cwd=original.path, check=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "-m",
                    "User work",
                ],
                cwd=original.path,
                check=True,
                capture_output=True,
            )
    with pytest.raises(WorktreeError, match="Cannot recover incomplete"):
        manager.ensure_exists("shared-run")
    assert target.read_text() == "keep user data\n"
    assert manager.list()[0].path == original.path


def test_pending_checkout_preserves_untracked_user_work(tmp_path: Path, _base_repo: Path) -> None:
    _assert_pending_user_work_is_preserved(tmp_path, _base_repo, "untracked")


def test_pending_checkout_preserves_ignored_user_work(tmp_path: Path, _base_repo: Path) -> None:
    _assert_pending_user_work_is_preserved(tmp_path, _base_repo, "ignored")


def test_pending_checkout_preserves_tracked_user_work(tmp_path: Path, _base_repo: Path) -> None:
    _assert_pending_user_work_is_preserved(tmp_path, _base_repo, "tracked")


def test_pending_checkout_preserves_user_commits(tmp_path: Path, _base_repo: Path) -> None:
    _assert_pending_user_work_is_preserved(tmp_path, _base_repo, "commit")


def test_forged_pending_marker_cannot_delete_a_reused_checkout(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    manager = WorktreeManager(repo, tmp_path / "worktrees")
    existing = manager.ensure_exists("forged")
    (existing.path / "important.txt").write_text("keep\n")
    digest = hashlib.sha256(os.fsencode("forged")).hexdigest()
    marker = repo / ".git/orchestrator-locks" / f"pending-{digest}.lock"
    marker.write_text(
        json.dumps(
            {
                "path": str(existing.path),
                "branch": existing.branch,
                "base_commit": existing.commit,
                "metadata": {},
            }
        )
    )
    with pytest.raises(WorktreeError, match="Cannot recover incomplete"):
        manager.ensure_exists("forged")
    assert (existing.path / "important.txt").read_text() == "keep\n"


def _write_between_inventory_and_quarantine(path: str, ready: Any, written: Any) -> None:
    if not ready.wait(20):
        raise AssertionError("inventory barrier not reached")
    (Path(path) / "late-user-work.txt").write_text("preserve the racing write\n")
    written.set()


def _interrupt_proof_transition(repo: str, worktrees: str, stage: str, ready: Any) -> None:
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


def _assert_interrupted_proof_does_not_block_retry(
    tmp_path: Path, base_repo: Path, stage: str
) -> None:
    repo, worktrees = tmp_path / "repo", tmp_path / "worktrees"
    shutil.copytree(base_repo, repo)
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    process = context.Process(
        target=_interrupt_proof_transition, args=(str(repo), str(worktrees), stage, ready)
    )
    process.start()
    try:
        assert ready.wait(20)
    finally:
        process.terminate()
        process.join(10)
    assert process.exitcode is not None and process.exitcode != 0
    proof_dir = worktrees / ".orchestrator-pending"
    before = {path.name: path.read_bytes() for path in proof_dir.iterdir()}
    assert before
    foreign = proof_dir / "unrelated-user-file"
    foreign.write_text("preserve\n")
    manager = WorktreeManager(repo, worktrees)
    resumed = manager.ensure_exists("interrupted-proof")
    if stage == "marker_removed":
        assert resumed.created is False
        manager.delete_path(resumed.path)
        resumed = manager.ensure_exists("interrupted-proof")
    assert resumed.created is True
    assert (resumed.path / ".worktree-manifest.json").is_file()
    assert foreign.read_text() == "preserve\n"
    assert any(
        (proof_dir / name).read_bytes() == data
        for name, data in before.items()
        if (proof_dir / name).exists()
    )


def test_first_proof_crash_does_not_block_retry(tmp_path: Path, _base_repo: Path) -> None:
    _assert_interrupted_proof_does_not_block_retry(tmp_path, _base_repo, "first_proof")


def test_proof_update_crash_does_not_block_retry(tmp_path: Path, _base_repo: Path) -> None:
    _assert_interrupted_proof_does_not_block_retry(tmp_path, _base_repo, "update_proof")


def test_marker_removal_crash_does_not_block_recreation(tmp_path: Path, _base_repo: Path) -> None:
    _assert_interrupted_proof_does_not_block_retry(tmp_path, _base_repo, "marker_removed")


def test_racing_user_write_is_preserved_in_quarantine(tmp_path: Path, _base_repo: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    worktrees = tmp_path / "worktrees"
    info = WorktreeManager(repo, worktrees).ensure_exists("late-work", defer_completion=True)
    context = multiprocessing.get_context("spawn")
    ready, written = context.Event(), context.Event()
    process = context.Process(
        target=_write_between_inventory_and_quarantine, args=(str(info.path), ready, written)
    )

    class PausedInventoryManager(WorktreeManager):
        count = 0

        def _check_pending_checkout_clean(self, path: Path, data: dict[str, object]) -> None:
            super()._check_pending_checkout_clean(path, data)
            self.count += 1
            if self.count == 2:
                ready.set()
                if not written.wait(20):
                    raise AssertionError("writer did not complete")

    process.start()
    try:
        with pytest.raises(WorktreeError, match="Cannot recover incomplete"):
            PausedInventoryManager(repo, worktrees).ensure_exists("late-work")
    finally:
        ready.set()
        process.join(20)
        if process.is_alive():
            process.terminate()
            process.join(10)
    assert process.exitcode == 0
    saved = list((worktrees / ".orchestrator-quarantine").glob("*/late-user-work.txt"))
    assert len(saved) == 1 and saved[0].read_text() == "preserve the racing write\n"


def _repo_ignoring_claude(tmp_path: Path, base_repo: Path) -> tuple[Path, Path]:
    repo, worktrees = tmp_path / "repo", tmp_path / "worktrees"
    shutil.copytree(base_repo, repo)
    (repo / ".gitignore").write_text(".claude/\n")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "Ignore settings",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    return repo, worktrees


def test_pending_clean_ignored_settings_are_recovered(tmp_path: Path, _base_repo: Path) -> None:
    repo, worktrees = _repo_ignoring_claude(tmp_path, _base_repo)
    manager = WorktreeManager(repo, worktrees)
    first = manager.ensure_exists("ignored-settings", defer_completion=True)
    second = manager.ensure_exists("ignored-settings")
    assert first.created and second.created
    assert (second.path / ".claude/settings.local.json").is_file()


def test_pending_ignored_sibling_is_preserved(tmp_path: Path, _base_repo: Path) -> None:
    repo, worktrees = _repo_ignoring_claude(tmp_path, _base_repo)
    manager = WorktreeManager(repo, worktrees)
    first = manager.ensure_exists("ignored-sibling", defer_completion=True)
    extra = first.path / ".claude/user-work.txt"
    extra.write_text("keep\n")
    with pytest.raises(WorktreeError, match="Cannot recover incomplete"):
        manager.ensure_exists("ignored-sibling")
    assert extra.read_text() == "keep\n"


def test_symlinked_lock_directory_cannot_redirect_ownership(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    target = tmp_path / "target"
    target.mkdir()
    (target / "data").write_text("preserve\n")
    (repo / ".git/orchestrator-locks").symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        WorktreeManager(repo, tmp_path / "worktrees").ensure_exists("unsafe")
    assert (target / "data").read_text() == "preserve\n"
    assert sorted(path.name for path in target.iterdir()) == ["data"]


def test_symlinked_proof_directory_cannot_redirect_records(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo, worktrees = tmp_path / "repo", tmp_path / "worktrees"
    shutil.copytree(_base_repo, repo)
    worktrees.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (target / "data").write_text("preserve\n")
    (worktrees / ".orchestrator-pending").symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError):
        WorktreeManager(repo, worktrees).ensure_exists("unsafe")
    assert (target / "data").read_text() == "preserve\n"
    assert sorted(path.name for path in target.iterdir()) == ["data"]


def test_symlinked_pending_records_never_overwrite_targets(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo, worktrees = tmp_path / "repo", tmp_path / "worktrees"
    shutil.copytree(_base_repo, repo)
    worktrees.mkdir()
    target = tmp_path / "target.txt"
    target.write_text("preserve\n")
    marker_digest = hashlib.sha256(os.fsencode("unsafe")).hexdigest()
    repo_digest = hashlib.sha256(os.fsencode((repo / ".git").resolve())).hexdigest()
    proof_dir = worktrees / ".orchestrator-pending"
    proof_dir.mkdir()
    proof = proof_dir / f"{repo_digest}-pending-{marker_digest}.lock-{'0' * 32}"
    proof.symlink_to(target)

    class FixedProofManager(WorktreeManager):
        def _pending_paths(self, run_id: str, token: str) -> tuple[Path, Path]:
            return super()._pending_paths(run_id, "0" * 32)

    with pytest.raises(OSError):
        FixedProofManager(repo, worktrees).ensure_exists("unsafe")
    assert target.read_text() == "preserve\n"
    proof.unlink()
    lock_dir = repo / ".git/orchestrator-locks"
    marker = lock_dir / f"pending-{marker_digest}.lock"
    marker.symlink_to(target)
    with pytest.raises(WorktreeError):
        WorktreeManager(repo, worktrees).ensure_exists("unsafe")
    assert target.read_text() == "preserve\n"


async def test_graph_preparation_lock_rejects_symlinked_file(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    target = tmp_path / "target.txt"
    target.write_text("preserve\n")
    lock = get_worktree_preparation_lock_path(repo, "unsafe")
    assert lock is not None
    lock.parent.mkdir()
    lock.symlink_to(target)
    entered = False

    async def operation() -> None:
        nonlocal entered
        entered = True

    with pytest.raises(OSError):
        await WorktreeMutationCoordinator().run(tmp_path, operation, lock_file=lock)
    assert not entered and target.read_text() == "preserve\n"


async def test_graph_preparation_lock_rejects_symlinked_directory(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    target = tmp_path / "target"
    target.mkdir()
    (target / "data").write_text("preserve\n")
    lock = get_worktree_preparation_lock_path(repo, "unsafe")
    assert lock is not None
    lock.parent.symlink_to(target, target_is_directory=True)

    async def operation() -> None:
        raise AssertionError("unsafe coordination directory was entered")

    with pytest.raises(OSError):
        await WorktreeMutationCoordinator().run(tmp_path, operation, lock_file=lock)
    assert (target / "data").read_text() == "preserve\n"
    assert sorted(path.name for path in target.iterdir()) == ["data"]


def test_same_run_ownership_does_not_depend_on_process_tmpdir(
    tmp_path: Path, _base_repo: Path
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(_base_repo, repo)
    worktrees = tmp_path / "worktrees"
    first_temp = tmp_path / "first-tmp"
    second_temp = tmp_path / "second-tmp"
    first_temp.mkdir()
    second_temp.mkdir()
    ready = tmp_path / "ready"
    started = tmp_path / "started"
    release = tmp_path / "release"
    first_result = tmp_path / "first-result.json"
    second_result = tmp_path / "second-result.json"
    probe = tmp_path / "worktree_probe.py"
    probe.write_text(
        """import json, sys, time, traceback
from pathlib import Path
from orchestrator.git import WorktreeManager

repo, worktrees, first, ready, started, release, output = sys.argv[1:]
class Manager(WorktreeManager):
    def _write_manifest(self, *args, **kwargs):
        if first == "yes":
            Path(ready).touch()
            deadline = time.monotonic() + 30
            while not Path(release).exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError("setup barrier timed out")
                time.sleep(0.01)
        return super()._write_manifest(*args, **kwargs)

try:
    Path(started).touch()
    info = Manager(Path(repo), Path(worktrees)).ensure_exists("shared-run")
    manifest = json.loads((info.path / ".worktree-manifest.json").read_text())
    result = {"path": str(info.path), "created": info.created, "run_id": manifest["run_id"]}
except BaseException:
    result = {"error": traceback.format_exc()}
Path(output).write_text(json.dumps(result))
""",
        encoding="utf-8",
    )

    def launch(first: bool, temp: Path, output: Path) -> subprocess.Popen[str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env["TMPDIR"] = str(temp)
        env["PRE_COMMIT_ALLOW_NO_CONFIG"] = "1"
        return subprocess.Popen(
            [
                sys.executable,
                str(probe),
                str(repo),
                str(worktrees),
                "yes" if first else "no",
                str(ready),
                str(started),
                str(release),
                str(output),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def await_file(path: Path, *, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while not path.exists():
            if time.monotonic() >= deadline:
                raise AssertionError(f"timed out waiting for {path.name}")
            time.sleep(0.01)

    first = launch(True, first_temp, first_result)
    second: subprocess.Popen[str] | None = None
    try:
        await_file(ready)
        started.unlink()
        second = launch(False, second_temp, second_result)
        await_file(started)
        deadline = time.monotonic() + 2
        while not second_result.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not second_result.exists(), "same-run ownership split across different TMPDIR values"
        release.touch()
        assert first.communicate(timeout=45)[0] == ""
        assert second.communicate(timeout=45)[0] == ""
        assert first.returncode == second.returncode == 0
        results = [json.loads(path.read_text()) for path in (first_result, second_result)]
        assert all("error" not in result for result in results), results
        assert results[0]["path"] == results[1]["path"]
        assert [result["created"] for result in results] == [True, False]
        assert all(result["run_id"] == "shared-run" for result in results)
    finally:
        release.touch(exist_ok=True)
        for process in (first, second):
            if process is not None and process.poll() is None:
                try:
                    process.communicate(timeout=45)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.communicate(timeout=10)
