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
    RunnerProcessIdentity,
    RunnerProcessState,
    stop_exact_runner_process,
)
from orchestrator import runners


@pytest.mark.graph_qualification
async def test_done_callback_retains_cancel_hook_owner_across_timeout_and_retry() -> None:
    """The production done callback cannot release a still-writing cancel hook."""
    hook_started = asyncio.Event()
    release_hook = asyncio.Event()
    owner_started = asyncio.Event()
    hook_calls = 0

    async def cancel_hook() -> None:
        nonlocal hook_calls
        hook_calls += 1
        hook_started.set()
        await release_hook.wait()

    async def owner() -> None:
        owner_started.set()
        await asyncio.Future()

    cancellation = ExecutionCancellation(runner_cancel=cancel_hook)
    registry = RunnerOwnedProcessRegistry(graceful_stop_timeout_seconds=0.02)
    registry.reserve("run", "execution", cancellation)
    task = asyncio.create_task(owner())
    registry.register("execution", task, cancellation)
    task.add_done_callback(lambda completed: registry.unregister("execution", completed))
    await owner_started.wait()
    # SignalConsumer fences first, joins the cancelled driver, and only then
    # calls quiesce_run. The owner must survive that real ordering gap.
    registry.prepare_run_quiescence("run", True, False)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert registry.is_running("execution")
    assert hook_calls == 0
    quiescence = asyncio.create_task(registry.quiesce_execution("execution"))
    try:
        await hook_started.wait()
        with pytest.raises(ProcessQuiescenceError, match="did not quiesce"):
            await quiescence
        assert task.done()
        assert registry.is_running("execution")
        release_hook.set()
        await registry.quiesce_execution("execution")
        assert hook_calls == 1
        assert not registry.is_running("execution")
    finally:
        release_hook.set()
        await asyncio.gather(task, quiescence, return_exceptions=True)


@pytest.mark.graph_qualification
async def test_uninspectable_root_cannot_be_accepted_as_exited() -> None:
    def uninspectable(_identity: RunnerProcessIdentity) -> RunnerProcessState:
        return RunnerProcessState.UNKNOWN

    with pytest.raises(ProcessQuiescenceError, match="state=unknown"):
        await stop_exact_runner_process(
            RunnerProcessIdentity(pid=1, create_time=0, command_sha256="uninspectable"),
            timeout_seconds=0.02,
            observe=uninspectable,
        )


@pytest.mark.asyncio
@pytest.mark.xdist_group("openhands-sdk")
async def test_openhands_cancel_joins_actual_conversation_thread_before_owner_release() -> None:
    started = threading.Event()
    allow_exit = threading.Event()

    class Conversation:
        def pause(self) -> None:
            pass

        def run(self) -> None:
            started.set()
            allow_exit.wait(timeout=5)

    agent = runners.OpenHandsAgent(api_key="test-key")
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
