import asyncio
import json
import sys
import psutil
from orchestrator.runners import RealStdioTransport


async def probe(mode):
    code = (
        "import signal,time,sys\n"
        + (
            "signal.signal(signal.SIGTERM,lambda *_: print('TERM',flush=True))\n"
            if mode != "cooperative"
            else ""
        )
        + "print('READY',flush=True)\ntime.sleep(120)\n"
    )
    p = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        code,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        assert await p.stdout.readline() == b"READY\n"
        t = RealStdioTransport(p)
        if mode == "cancelled":
            closing = asyncio.create_task(t.close())
            assert await p.stdout.readline() == b"TERM\n"
            closing.cancel()
            try:
                await closing
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("cancellation was not propagated")
        else:
            await t.close()
        assert p.returncode is not None and not psutil.pid_exists(p.pid)
        print(
            json.dumps(
                {
                    "mode": mode,
                    "pid": p.pid,
                    "returncode": p.returncode,
                    "pid_exists_after_close": False,
                }
            )
        )
    finally:
        if p.returncode is None:
            p.kill()
        await p.wait()


async def main():
    for m in ["cooperative", "term_ignoring", "cancelled"]:
        await probe(m)


asyncio.run(main())
