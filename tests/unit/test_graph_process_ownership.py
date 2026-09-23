"""Joined child-process proof for graph execution cancellation ownership."""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path

import pytest

from orchestrator.graph_runtime.errors import ProcessQuiescenceError
from orchestrator.graph_runtime.process_ownership import (
    ExecutionCancellation,
    RunnerOwnedProcessRegistry,
    read_runner_process_identity,
    observe_runner_process,
    quiesce_observed_runner_process,
    RunnerProcessState,
    signal_exact_runner_process,
)
from orchestrator.runners import OpenHandsAgent


@pytest.mark.asyncio
async def test_openhands_cancel_joins_actual_conversation_thread_before_owner_release() -> None:
    started = threading.Event()
    allow_exit = threading.Event()

    class Conversation:
        def pause(self) -> None:
            pass

        def run(self) -> None:
            started.set()
            allow_exit.wait(timeout=5)

    agent = OpenHandsAgent(api_key="test-key")
    conversation = Conversation()
    agent._conversation = conversation
    worker = asyncio.create_task(asyncio.to_thread(conversation.run))
    agent._conversation_worker = worker
    cancellation = ExecutionCancellation(runner_cancel=agent.cancel)
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=2)
    registry.reserve("run", "exec", cancellation)

    async def owner() -> None:
        await asyncio.shield(worker)

    task = asyncio.create_task(owner())
    registry.register("exec", task, cancellation)
    try:
        assert await asyncio.to_thread(started.wait, 2)
        quiescence = asyncio.create_task(registry.quiesce_run("run"))
        await asyncio.sleep(0.05)
        assert not quiescence.done()
        assert registry.is_running("exec")
        allow_exit.set()
        await asyncio.wait_for(quiescence, timeout=3)
        assert worker.done()
        assert not registry.is_running("exec")
    finally:
        allow_exit.set()
        await asyncio.gather(worker, task, return_exceptions=True)


@pytest.mark.asyncio
async def test_quiesce_joins_nested_runner_waiter_and_owned_child(tmp_path: Path) -> None:
    marker = tmp_path / "child-writes.txt"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        (
            "import pathlib, sys, time; path = pathlib.Path(sys.argv[1]); "
            "\nwhile True:\n"
            " path.open('a', encoding='utf-8').write('write\\n')\n"
            " time.sleep(0.01)\n"
        ),
        str(marker),
    )

    async def cancel_runner() -> None:
        if process.returncode is None:
            process.terminate()
        await process.wait()

    async def nested_waiter() -> None:
        child_wait = asyncio.create_task(process.wait())
        try:
            await asyncio.shield(child_wait)
        except asyncio.CancelledError:
            cleanup_started.set()
            await asyncio.shield(allow_cleanup.wait())
            await asyncio.shield(child_wait)
            raise

    cancellation = ExecutionCancellation(runner_cancel=cancel_runner)
    registry = RunnerOwnedProcessRegistry()
    registry.reserve("run-1", "execution-1", cancellation)
    owner = asyncio.create_task(nested_waiter())
    registry.register("execution-1", owner, cancellation)
    cleanup_started = asyncio.Event()
    allow_cleanup = asyncio.Event()

    try:
        async with asyncio.timeout(5):
            while not marker.exists() or marker.stat().st_size == 0:
                await asyncio.sleep(0.01)
        quiescence = asyncio.create_task(registry.quiesce_run("run-1", runner_loss=False))
        async with asyncio.timeout(5):
            await cleanup_started.wait()
        quiescence.cancel()
        quiescence.cancel()
        allow_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await quiescence
        assert owner.done()
        assert process.returncode is not None
        writes_at_quiescence = marker.read_bytes()
        await asyncio.sleep(0.05)
        assert marker.read_bytes() == writes_at_quiescence
        assert not registry.is_running("execution-1")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.asyncio
async def test_quiesce_escalates_only_exact_owned_process(tmp_path: Path) -> None:
    marker = tmp_path / "term-resistant-child-writes.txt"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        (
            "import pathlib, signal, sys, time; path = pathlib.Path(sys.argv[1]); "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "while True:\n"
            " path.open('a', encoding='utf-8').write('write\\n')\n"
            " time.sleep(0.01)\n"
        ),
        str(marker),
    )
    unrelated = await asyncio.create_subprocess_exec("/bin/sleep", "60")
    identity = read_runner_process_identity(process.pid)
    assert identity is not None

    async def uncooperative_runner() -> None:
        while process.returncode is None:
            try:
                await asyncio.shield(process.wait())
            except asyncio.CancelledError:
                continue

    cancellation = ExecutionCancellation(
        runner_cancel=_no_op_cancel,
        runner_process_identity=identity,
    )
    registry = RunnerOwnedProcessRegistry(
        graceful_stop_timeout_seconds=0.03,
        terminate_timeout_seconds=0.5,
    )
    registry.reserve("run-2", "execution-2", cancellation)
    owner = asyncio.create_task(uncooperative_runner())
    registry.register("execution-2", owner, cancellation)

    try:
        async with asyncio.timeout(5):
            while not marker.exists() or marker.stat().st_size == 0:
                await asyncio.sleep(0.01)
        await registry.quiesce_run("run-2", runner_loss=False)
        assert owner.done()
        assert process.returncode is not None
        assert unrelated.returncode is None
        writes_before = marker.stat().st_size
        await asyncio.sleep(0.05)
        assert marker.stat().st_size == writes_before
        assert not registry.is_running("execution-2")
    finally:
        if process.returncode is None:
            signal_exact_runner_process(identity, force=True)
            await process.wait()
        if unrelated.returncode is None:
            unrelated.terminate()
            await unrelated.wait()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.asyncio
async def test_live_root_with_uninspectable_descendants_stays_fenced(tmp_path: Path) -> None:
    marker = tmp_path / "descendant-writes.txt"
    child_pid_file = tmp_path / "descendant.pid"
    child_code = (
        "import os,pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
        "p=pathlib.Path(sys.argv[2]);\nwhile True:\n"
        " p.open('a').write('write\\n'); time.sleep(0.01)"
    )
    root_code = (
        "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',sys.argv[2],"
        "sys.argv[1],sys.argv[3]], start_new_session=True); time.sleep(60)"
    )
    root = await asyncio.create_subprocess_exec(
        sys.executable, "-c", root_code, str(child_pid_file), child_code, str(marker)
    )
    root_identity = read_runner_process_identity(root.pid)
    assert root_identity is not None
    unrelated = await asyncio.create_subprocess_exec("/bin/sleep", "60")

    try:
        async with asyncio.timeout(5):
            while not child_pid_file.exists() or not marker.exists():
                await asyncio.sleep(0.01)
        child_identity = read_runner_process_identity(int(child_pid_file.read_text()))
        assert child_identity is not None
        blocked = False
        try:
            await quiesce_observed_runner_process(root_identity, terminate_timeout_seconds=0.5)
        except ProcessQuiescenceError:
            blocked = True
        assert unrelated.returncode is None
        if blocked:
            assert observe_runner_process(child_identity) is RunnerProcessState.ALIVE
            writes_before = marker.stat().st_size
            await asyncio.sleep(0.05)
            assert marker.stat().st_size > writes_before
        else:
            await asyncio.wait_for(root.wait(), timeout=2)
            assert observe_runner_process(child_identity) is RunnerProcessState.GONE
            writes_at_quiescence = marker.read_bytes()
            await asyncio.sleep(0.05)
            assert marker.read_bytes() == writes_at_quiescence
    finally:
        if root.returncode is None:
            root.kill()
            await root.wait()
        if child_pid_file.exists():
            child_identity = read_runner_process_identity(int(child_pid_file.read_text()))
            if child_identity is not None:
                signal_exact_runner_process(child_identity, force=True)
        if unrelated.returncode is None:
            unrelated.terminate()
            await unrelated.wait()


@pytest.mark.asyncio
async def test_reaped_root_with_live_descendant_fails_closed(tmp_path: Path) -> None:
    marker = tmp_path / "orphan-descendant-writes.txt"
    child_pid_file = tmp_path / "orphan-descendant.pid"
    child_code = (
        "import os,pathlib,sys,time; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
        "p=pathlib.Path(sys.argv[2]);\nwhile True:\n"
        " p.open('a').write('write\\n'); time.sleep(0.01)"
    )
    root_code = (
        "import subprocess,sys; subprocess.Popen([sys.executable,'-c',sys.argv[2],"
        "sys.argv[1],sys.argv[3]], start_new_session=True)"
    )
    root = await asyncio.create_subprocess_exec(
        sys.executable, "-c", root_code, str(child_pid_file), child_code, str(marker)
    )
    root_identity = read_runner_process_identity(root.pid)
    assert root_identity is not None

    try:
        await asyncio.wait_for(root.wait(), timeout=2)
        async with asyncio.timeout(5):
            while not child_pid_file.exists() or not marker.exists():
                await asyncio.sleep(0.01)
        with pytest.raises(ProcessQuiescenceError, match="root is gone"):
            await quiesce_observed_runner_process(root_identity, terminate_timeout_seconds=0.2)
        writes_before = marker.stat().st_size
        await asyncio.sleep(0.05)
        assert marker.stat().st_size > writes_before
    finally:
        if child_pid_file.exists():
            child_identity = read_runner_process_identity(int(child_pid_file.read_text()))
            if child_identity is not None:
                signal_exact_runner_process(child_identity, force=True)


@pytest.mark.asyncio
async def test_completed_wrapper_keeps_child_writer_fenced_until_exact_exit(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "orphan-writer.txt"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        (
            "import pathlib, signal, sys, time; path = pathlib.Path(sys.argv[1]); "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "while True:\n"
            " path.open('a', encoding='utf-8').write('write\\n')\n"
            " time.sleep(0.01)\n"
        ),
        str(marker),
    )
    unrelated = await asyncio.create_subprocess_exec("/bin/sleep", "60")
    identity = read_runner_process_identity(process.pid)
    assert identity is not None

    async def promptly_returning_wrapper() -> None:
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # This models an adapter whose outer execute task returns promptly
            # while its reported child was not joined or reaped.
            return

    cancellation = ExecutionCancellation(
        runner_cancel=_no_op_cancel,
        runner_process_identity=identity,
        process_identity_required=True,
    )
    registry = RunnerOwnedProcessRegistry(
        graceful_stop_timeout_seconds=0.03,
        terminate_timeout_seconds=0.5,
    )
    registry.reserve("run-orphan", "execution-orphan", cancellation)
    owner = asyncio.create_task(promptly_returning_wrapper())
    registry.register("execution-orphan", owner, cancellation)

    try:
        async with asyncio.timeout(5):
            while not marker.exists() or marker.stat().st_size == 0:
                await asyncio.sleep(0.01)
        owner.cancel()
        await owner
        # The real unregister callback runs after wrapper completion. It must
        # retain authority because the exact reported writer remains alive.
        registry.unregister("execution-orphan", owner)
        assert registry.is_running("execution-orphan")
        assert process.returncode is None
        writes_before_quiescence = marker.read_bytes()

        blocked = False
        try:
            await registry.quiesce_run("run-orphan", runner_loss=False)
        except ProcessQuiescenceError:
            blocked = True
            assert registry.is_running("execution-orphan")
            assert observe_runner_process(identity) is RunnerProcessState.ALIVE
        if blocked:
            signal_exact_runner_process(identity, force=True)
        await asyncio.wait_for(process.wait(), timeout=2)
        assert unrelated.returncode is None
        assert process.returncode is not None
        if blocked:
            with pytest.raises(ProcessQuiescenceError, match="root is gone"):
                await registry.quiesce_run("run-orphan", runner_loss=False)
            assert registry.is_running("execution-orphan")
            assert cancellation.process_identity_required is True
        else:
            assert not registry.is_running("execution-orphan")
            assert cancellation.process_identity_required is False
        writes_at_quiescence = marker.read_bytes()
        assert writes_at_quiescence.startswith(writes_before_quiescence)
        await asyncio.sleep(0.05)
        assert marker.read_bytes() == writes_at_quiescence
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if unrelated.returncode is None:
            unrelated.terminate()
            await unrelated.wait()
        if not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)


async def _no_op_cancel() -> None:
    return None


@pytest.mark.asyncio
async def test_owner_cannot_fence_itself_until_runner_call_unwinds() -> None:
    cancellation = ExecutionCancellation(runner_call_active=True)
    registry = RunnerOwnedProcessRegistry()
    registry.reserve("run", "execution", cancellation)
    start = asyncio.Event()
    finished = asyncio.Event()

    async def owner() -> None:
        await start.wait()
        with pytest.raises(ProcessQuiescenceError, match="runner is still active"):
            await registry.quiesce_execution("execution")
        cancellation.runner_call_active = False
        await registry.quiesce_execution("execution")
        finished.set()

    task = asyncio.create_task(owner())
    registry.register("execution", task, cancellation)
    start.set()
    await asyncio.wait_for(finished.wait(), timeout=2)
    await task
    registry.unregister("execution", task)
    assert not registry.is_running("execution")


@pytest.mark.asyncio
async def test_cancelled_owner_drains_exact_recovery_delegate_before_release() -> None:
    cancellation = ExecutionCancellation(runner_call_active=True)
    registry = RunnerOwnedProcessRegistry()
    registry.reserve("run", "execution", cancellation)
    runner_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    finish_cleanup = asyncio.Event()

    async def cleanup() -> None:
        await registry.quiesce_execution("execution")
        cleanup_started.set()
        await finish_cleanup.wait()

    async def owner() -> None:
        try:
            runner_started.set()
            await asyncio.Future()
        except asyncio.CancelledError:
            cancellation.runner_call_active = False
            cleanup_task = asyncio.create_task(cleanup())
            cancellation.recovery_cleanup_task = cleanup_task
            try:
                while not cleanup_task.done():
                    try:
                        await asyncio.shield(cleanup_task)
                    except asyncio.CancelledError:
                        continue
                cleanup_task.result()
            finally:
                cancellation.recovery_cleanup_task = None

    owner_task = asyncio.create_task(owner())
    registry.register("execution", owner_task, cancellation)
    try:
        await asyncio.wait_for(runner_started.wait(), timeout=2)
        owner_task.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        owner_task.cancel()
        owner_task.cancel()
        await asyncio.sleep(0)
        assert not owner_task.done()
        assert registry.is_running("execution")
        finish_cleanup.set()
        await asyncio.wait_for(owner_task, timeout=2)
        registry.unregister("execution", owner_task)
        assert not registry.is_running("execution")
    finally:
        finish_cleanup.set()
        if not owner_task.done():
            owner_task.cancel()
        await asyncio.gather(owner_task, return_exceptions=True)
