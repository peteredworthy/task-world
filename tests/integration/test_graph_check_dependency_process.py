"""Dependency installers share the supervised check process boundary."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.git import snapshot
from orchestrator.graph_runtime import ProcessQuiescenceError
from orchestrator.graph_runtime.check_execution import (
    CheckWorkspaceExecutionRequest,
    execute_check_workspace,
)
from tests.integration.test_graph_check_process_ownership import (
    _live_process,
    _release_child,
    _wait_for_path,
)

pytestmark = pytest.mark.graph_qualification


@cache
def _captured_packages(
    packages: tuple[str, ...],
) -> tuple[tempfile.TemporaryDirectory[str], Any]:
    """One captured repository per package list for this process, removed when it exits."""
    directory = tempfile.TemporaryDirectory(prefix="orchestrator-test-packages-")
    repo = Path(directory.name)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    for package in packages:
        folder = repo / package
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "package.json").write_text('{"name":"fixture","version":"1.0.0"}\n')
        (folder / "package-lock.json").write_text('{"name":"fixture","lockfileVersion":3}\n')
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "candidate",
        ],
        cwd=repo,
        check=True,
    )
    return directory, snapshot(repo, "dependency ownership")


def _fixture(tmp_path: Path, *, packages: tuple[str, ...] = (".",)) -> tuple[Path, Any, Path]:
    directory, captured = _captured_packages(packages)
    repo = Path(shutil.copytree(directory.name, tmp_path / "repo"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(
        f"#!{sys.executable}\n"
        "import os,subprocess,sys,time\n"
        "from pathlib import Path\n"
        "args=sys.argv[1:]\n"
        "if args and args[0]=='ci':\n"
        "    marker=Path(os.environ['FAKE_NPM_MARKER'])\n"
        "    log=Path(os.environ['FAKE_NPM_LOG'])\n"
        "    with log.open('a') as output: output.write(Path.cwd().name+'\\n')\n"
        "    mode=os.environ['FAKE_NPM_MODE']\n"
        "    if mode=='child':\n"
        '        child_code="import os,time; from pathlib import Path; "\n'
        "        child_code+=\"Path(os.environ['FAKE_NPM_MARKER']).write_text(str(os.getpid())+'\\\\n'+os.getcwd()); \"\n"
        "        child_code+=\"release=Path(os.environ['FAKE_NPM_RELEASE']);\\nwhile not release.exists(): time.sleep(.02)\"\n"
        "        subprocess.Popen([sys.executable,'-c',child_code],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
        "        while not marker.exists() or not marker.read_text().strip(): time.sleep(.01)\n"
        "    elif mode=='hold':\n"
        "        start_release=os.environ.get('FAKE_NPM_START_RELEASE')\n"
        "        while start_release and not Path(start_release).exists(): time.sleep(.02)\n"
        "        marker.write_text(str(os.getpid())+'\\n'+os.getcwd())\n"
        "        while not Path(os.environ['FAKE_NPM_RELEASE']).exists(): time.sleep(.02)\n"
        "    elif mode=='fail':\n"
        "        print('fixture install failure',file=sys.stderr)\n"
        "        raise SystemExit(7)\n"
        "    elif mode=='symlink':\n"
        "        Path('node_modules').symlink_to(os.environ['FAKE_NPM_EXTERNAL'],target_is_directory=True)\n"
        "        marker.write_text(str(os.getpid())+'\\n'+os.getcwd())\n"
        "elif args and args[0]=='--fail-check':\n"
        "    raise SystemExit(3)\n"
        "else:\n"
        "    if 'FAKE_NPM_CHECK_MARKER' in os.environ: Path(os.environ['FAKE_NPM_CHECK_MARKER']).touch()\n"
        "    print('fixture check passed')\n"
    )
    npm.chmod(0o755)
    return repo, captured, npm


def _environment(tmp_path: Path, npm: Path, mode: str) -> dict[str, str]:
    return {
        **os.environ,
        "PATH": str(npm.parent) + os.pathsep + os.environ.get("PATH", ""),
        "FAKE_NPM_MODE": mode,
        "FAKE_NPM_MARKER": str(tmp_path / "process.pid"),
        "FAKE_NPM_LOG": str(tmp_path / "install.log"),
        "FAKE_NPM_RELEASE": str(tmp_path / "release"),
    }


def _request(
    repo: Path, captured: Any, npm: Path, check: str = "--version"
) -> CheckWorkspaceExecutionRequest:
    return CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation=[str(npm), check],
        command_text=shlex.join([str(npm), check]),
        shell=False,
        timeout_seconds=5,
        snapshot_id=captured.id,
        snapshot_ref=captured.ref,
        expected_commit_sha=captured.commit_sha,
        expected_tree_sha=captured.tree_sha,
    )


@pytest.mark.asyncio
async def test_dependency_success_joins_output_closed_group_child(tmp_path: Path) -> None:
    repo, captured, npm = _fixture(tmp_path)
    marker, release = tmp_path / "process.pid", tmp_path / "release"
    try:
        result = await asyncio.wait_for(
            execute_check_workspace(
                _request(repo, captured, npm),
                FilesystemArtifactStore(tmp_path / "artifacts"),
                process_environment=_environment(tmp_path, npm, "child"),
            ),
            timeout=15,
        )
        assert result.status == "passed"
        assert [item.status for item in result.dependency_provisioning] == ["provisioned"]
        assert not _live_process(int(marker.read_text().splitlines()[0]))
        assert not Path(result.worktree.path).exists()
    finally:
        await _release_child(marker, release)


@pytest.mark.asyncio
async def test_dependency_timeout_is_reported_without_failing_passing_check(tmp_path: Path) -> None:
    repo, captured, npm = _fixture(tmp_path)
    marker, release = tmp_path / "process.pid", tmp_path / "release"
    release_start = tmp_path / "publish-installer-pid"
    start_observed = False
    deferred_signal = asyncio.Event()

    def signal_after_start_observed(pgid: int, sig: int) -> None:
        # Under parallel load the real timeout can expire before the child
        # writes its PID. Keep the group owned until the test has observed the
        # started installer, then let the supervisor signal the real group.
        if sig and not start_observed:
            deferred_signal.set()
            raise PermissionError(1, "installer start has not been observed")
        os.killpg(pgid, sig)

    task = asyncio.create_task(
        execute_check_workspace(
            _request(repo, captured, npm),
            FilesystemArtifactStore(tmp_path / "artifacts"),
            process_environment={
                **_environment(tmp_path, npm, "hold"),
                "FAKE_NPM_START_RELEASE": str(release_start),
            },
            process_group_signaler=signal_after_start_observed,
            dependency_timeout_seconds=0.3,
        )
    )
    try:
        async with asyncio.timeout(15):
            await deferred_signal.wait()
        assert not marker.exists()
        release_start.touch()
        await _wait_for_path(marker, task)
        pid_text, checkout_text = marker.read_text().splitlines()
        assert not task.done() and _live_process(int(pid_text)) and Path(checkout_text).is_dir()
        start_observed = True
        result = await asyncio.wait_for(asyncio.shield(task), timeout=15)
        assert result.status == result.classification == "passed"
        assert result.dependency_provisioning[0].status == "failed"
        assert "timed out" in result.dependency_provisioning[0].detail
        assert not _live_process(int(pid_text))
        assert not Path(result.worktree.path).exists()
    finally:
        start_observed = True
        release_start.touch()
        release.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _release_child(marker, release)


@pytest.mark.asyncio
async def test_dependency_denial_and_repeated_cancellation_retain_checkout(tmp_path: Path) -> None:
    repo, captured, npm = _fixture(tmp_path)
    marker, release = tmp_path / "process.pid", tmp_path / "release"
    denial = asyncio.Event()
    allow_signal = False

    def signal_group(pgid: int, sig: int) -> None:
        if sig != 0 and not allow_signal:
            denial.set()
            raise PermissionError(1, "Operation not permitted")
        os.killpg(pgid, sig)

    task = asyncio.create_task(
        execute_check_workspace(
            _request(repo, captured, npm),
            FilesystemArtifactStore(tmp_path / "artifacts"),
            process_environment=_environment(tmp_path, npm, "hold"),
            process_group_signaler=signal_group,
            dependency_timeout_seconds=0.3,
        )
    )
    try:
        await _wait_for_path(marker, task)
        async with asyncio.timeout(10):
            await denial.wait()
        pid_text, checkout_text = marker.read_text().splitlines()
        assert not task.done() and _live_process(int(pid_text)) and Path(checkout_text).is_dir()
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done() and _live_process(int(pid_text)) and Path(checkout_text).is_dir()
        allow_signal = True
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 10)
        assert not _live_process(int(pid_text)) and not Path(checkout_text).exists()
    finally:
        allow_signal = True
        release.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _release_child(marker, release)


@pytest.mark.asyncio
async def test_dependency_unexpected_teardown_error_retains_live_checkout(tmp_path: Path) -> None:
    repo, captured, npm = _fixture(tmp_path)
    marker, release = tmp_path / "process.pid", tmp_path / "release"
    start_observed = False

    def fail_signal(pgid: int, sig: int) -> None:
        if sig and not start_observed:
            raise PermissionError(1, "installer start has not been observed")
        if sig:
            raise RuntimeError("signaler unexpectedly failed")
        os.killpg(pgid, sig)

    task = asyncio.create_task(
        execute_check_workspace(
            _request(repo, captured, npm),
            FilesystemArtifactStore(tmp_path / "artifacts"),
            process_environment=_environment(tmp_path, npm, "hold"),
            process_group_signaler=fail_signal,
            dependency_timeout_seconds=0.5,
        )
    )
    checkout: Path | None = None
    try:
        await _wait_for_path(marker, task)
        pid_text, checkout_text = marker.read_text().splitlines()
        checkout = Path(checkout_text)
        assert not task.done() and _live_process(int(pid_text)) and checkout.is_dir()
        start_observed = True
        with pytest.raises(ProcessQuiescenceError, match="cleanup is unconfirmed") as error:
            await asyncio.wait_for(asyncio.shield(task), 10)
        assert str(checkout) in str(error.value)
        assert checkout.is_dir() and _live_process(int(pid_text))
    finally:
        start_observed = True
        release.touch()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await _release_child(marker, release)
        if checkout is not None and checkout.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)], cwd=repo, check=True
            )


@pytest.mark.asyncio
async def test_dependency_symlink_root_is_rejected_before_check(tmp_path: Path) -> None:
    repo, captured, npm = _fixture(tmp_path)
    outside = tmp_path / "outside-dependencies"
    outside.mkdir()
    marker = tmp_path / "process.pid"
    check_marker = tmp_path / "check-ran"
    environment = {
        **_environment(tmp_path, npm, "symlink"),
        "FAKE_NPM_EXTERNAL": str(outside),
        "FAKE_NPM_CHECK_MARKER": str(check_marker),
    }
    checkout: Path | None = None
    try:
        with pytest.raises(
            ProcessQuiescenceError, match="snapshot.*(?:changed|drift|differ)"
        ) as error:
            await execute_check_workspace(
                _request(repo, captured, npm),
                FilesystemArtifactStore(tmp_path / "artifacts"),
                process_environment=environment,
            )
        _, checkout_text = marker.read_text().splitlines()
        checkout = Path(checkout_text)
        assert str(checkout) in str(error.value)
        assert (checkout / "node_modules").is_symlink()
        assert not check_marker.exists()
    finally:
        if checkout is None and marker.exists():
            lines = marker.read_text().splitlines()
            if len(lines) > 1:
                checkout = Path(lines[1])
        if checkout is not None and checkout.exists():
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)], cwd=repo, check=True
            )


async def _assert_dependency_failure_check(
    tmp_path: Path, check: str, status: str, classification: str
) -> None:
    repo, captured, npm = _fixture(tmp_path)
    result = await execute_check_workspace(
        _request(repo, captured, npm, check),
        FilesystemArtifactStore(tmp_path / "artifacts"),
        process_environment=_environment(tmp_path, npm, "fail"),
    )
    assert result.status == status
    assert result.classification == classification
    assert result.dependency_provisioning[0].status == "failed"
    assert "fixture install failure" in result.dependency_provisioning[0].detail


@pytest.mark.asyncio
async def test_dependency_failure_preserves_passing_check(tmp_path: Path) -> None:
    await _assert_dependency_failure_check(tmp_path, "--version", "passed", "passed")


@pytest.mark.asyncio
async def test_dependency_failure_classifies_failing_check(tmp_path: Path) -> None:
    await _assert_dependency_failure_check(tmp_path, "--fail-check", "failed", "environment_error")


@pytest.mark.asyncio
async def test_dependency_packages_are_provisioned_sequentially(tmp_path: Path) -> None:
    repo, captured, npm = _fixture(tmp_path, packages=("ui", "site"))
    command = (
        f"{shlex.quote(str(npm))} --prefix ui test && {shlex.quote(str(npm))} --prefix site test"
    )
    request = CheckWorkspaceExecutionRequest(
        source_worktree_path=str(repo),
        invocation=command,
        command_text=command,
        shell=True,
        timeout_seconds=5,
        snapshot_id=captured.id,
        snapshot_ref=captured.ref,
        expected_commit_sha=captured.commit_sha,
        expected_tree_sha=captured.tree_sha,
    )
    result = await execute_check_workspace(
        request,
        FilesystemArtifactStore(tmp_path / "artifacts"),
        process_environment=_environment(tmp_path, npm, "success"),
    )
    assert result.status == "passed"
    assert [item.package_dir for item in result.dependency_provisioning] == ["ui", "site"]
    assert (tmp_path / "install.log").read_text().splitlines() == ["ui", "site"]
