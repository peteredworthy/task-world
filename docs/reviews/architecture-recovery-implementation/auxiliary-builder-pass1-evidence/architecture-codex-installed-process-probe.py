import asyncio
import json
import os
import shutil
import tempfile
import psutil
from orchestrator.runners import RealStdioTransport


async def main():
    executable = shutil.which("codex")
    assert executable is not None
    with tempfile.TemporaryDirectory(prefix="codex-owned-initialize-") as home:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"OPENAI_API_KEY", "CODEX_HOME"}
        }
        env["CODEX_HOME"] = home
        process = await asyncio.create_subprocess_exec(
            executable,
            "app-server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        transport = RealStdioTransport(process)
        try:
            await transport.send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {"name": "architecture-owned-root-probe", "version": "1"},
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            async with asyncio.timeout(10):
                response = await transport.recv()
            assert response.get("id") == 1 and "result" in response, response
            await transport.close()
            assert process.returncode is not None and not psutil.pid_exists(process.pid)
            print(
                json.dumps(
                    {
                        "runner": "codex_server",
                        "boundary": "installed app-server initialize/close",
                        "pid": process.pid,
                        "returncode": process.returncode,
                        "pid_alive_after_close": False,
                        "model_calls": 0,
                        "isolated_codex_home": True,
                    }
                )
            )
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()


asyncio.run(main())
