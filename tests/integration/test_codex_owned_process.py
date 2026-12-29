"""Real owned-root termination and join proof for Codex stdio transport."""

import asyncio
import sys
from pathlib import Path
from typing import Any

import psutil
import pytest

from orchestrator.runners import (
    CodexServerAgent,
    ExecutionContext,
    RealStdioTransport,
    AgentExecutionError,
)


async def _owned_process(ignore_term: bool = True) -> asyncio.subprocess.Process:
    source = "import os,signal,time\n"
    if ignore_term:
        # Not print(): the signal may interrupt the print below, which then refuses another.
        source += "signal.signal(signal.SIGTERM,lambda *_: os.write(1,b'TERM\\n'))\n"
    source += "print('READY',flush=True)\ntime.sleep(120)\n"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        source,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert process.stdout is not None
    assert await asyncio.wait_for(process.stdout.readline(), 5) == b"READY\n"
    return process


async def _cleanup(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.kill()
    await process.wait()


async def _prove_join(ignore_term: bool) -> None:
    process = await _owned_process(ignore_term)
    transport = RealStdioTransport(process)
    try:
        await transport.close()
        assert process.returncode is not None, "close returned while the owned root remained live"
        assert not psutil.pid_exists(process.pid)
    finally:
        await _cleanup(process)


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_codex_transport_close_joins_cooperative_owned_root() -> None:
    await _prove_join(False)


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_codex_transport_close_kills_and_joins_term_ignoring_owned_root() -> None:
    await _prove_join(True)


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_codex_transport_cancelled_close_drains_the_exact_owned_root() -> None:
    process = await _owned_process()
    transport = RealStdioTransport(process)
    closing = asyncio.create_task(transport.close())
    try:
        assert process.stdout is not None
        assert await asyncio.wait_for(process.stdout.readline(), 5) == b"TERM\n"
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert process.returncode is not None
        assert not psutil.pid_exists(process.pid)
    finally:
        await _cleanup(process)
        await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_codex_consuming_agent_success_joins_its_real_app_server_root(tmp_path: Path) -> None:
    script = tmp_path / "app_server.py"
    script.write_text(
        "import json,signal,sys,time\n"
        "signal.signal(signal.SIGTERM,signal.SIG_IGN)\n"
        "def send(value): print(json.dumps(value),flush=True)\n"
        "for line in sys.stdin:\n"
        " request=json.loads(line); method=request.get('method'); ident=request.get('id')\n"
        " if method=='initialize': send({'id':ident,'result':{'userAgent':'owned-root-probe'}})\n"
        " elif method=='thread/start': send({'id':ident,'result':{'thread':{'id':'thread-probe'}}})\n"
        " elif method=='turn/start':\n"
        "  send({'id':ident,'result':{'turn':{'id':'turn-probe','status':'inProgress'}}})\n"
        "  send({'method':'turn/completed','params':{'threadId':'thread-probe','turn':{'id':'turn-probe','status':'completed'}}})\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    owned: list[asyncio.subprocess.Process] = []
    homes: list[Path] = []

    async def spawn(*argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        del argv
        homes.append(Path(kwargs["env"]["CODEX_HOME"]))
        process = await asyncio.create_subprocess_exec(sys.executable, str(script), **kwargs)
        owned.append(process)
        return process

    async def checklist(*args: Any) -> None:
        pass

    async def submit(*args: Any) -> None:
        pass

    agent = CodexServerAgent(api_key=None, _environ={}, subprocess_factory=spawn)
    try:
        result = await agent.execute(
            ExecutionContext(
                run_id="owned-probe",
                task_id="probe",
                working_dir=str(tmp_path),
                prompt="No model is called",
                requirements=[],
            ),
            checklist,
            submit,
        )
        assert result.success, result.error
        assert len(owned) == 1
        assert owned[0].returncode is not None
        assert not psutil.pid_exists(owned[0].pid)
        assert not homes[0].exists()
    finally:
        for process in owned:
            await _cleanup(process)


@pytest.mark.graph_qualification
@pytest.mark.asyncio
async def test_codex_consuming_agent_does_not_swallow_a_typed_owned_close_failure(
    tmp_path: Path,
) -> None:
    owned: list[asyncio.subprocess.Process] = []
    homes: list[Path] = []

    async def spawn(*argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        del argv
        homes.append(Path(kwargs["env"]["CODEX_HOME"]))
        # EOF provides a real session failure and enters consuming-agent cleanup.
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "print('not-json',flush=True)", **kwargs
        )
        owned.append(process)
        return process

    class FailingCloseOwner(RealStdioTransport):
        async def close(self) -> None:
            await super().close()
            raise AgentExecutionError("codex_server", "scripted owned-close failure")

    async def noop(*args: Any) -> None:
        pass

    agent = CodexServerAgent(
        api_key=None, _environ={}, subprocess_factory=spawn, transport_factory=FailingCloseOwner
    )
    try:
        with pytest.raises(AgentExecutionError, match="scripted owned-close failure"):
            await agent.execute(
                ExecutionContext(
                    run_id="close-failure",
                    task_id="probe",
                    working_dir=str(tmp_path),
                    prompt="no model",
                    requirements=[],
                ),
                noop,
                noop,
            )
        assert owned[0].returncode is not None
        assert not psutil.pid_exists(owned[0].pid)
        assert not homes[0].exists()
    finally:
        for process in owned:
            await _cleanup(process)
