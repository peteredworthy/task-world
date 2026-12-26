"""Child Python processes that start with the runtime already imported.

Importing the runtime costs a fresh interpreter more than a second of CPU, and
restart tests need many processes that do little else. Here one clean process
imports it once and forks every child from itself. A child is a real process of
its own: it has its own pid, environment, directory and temporary directory,
and it ends only when it exits or is killed. It starts with modules loaded and
nothing running: no thread, no event loop and no open database.

Use a fresh interpreter instead when start-up itself is under test.

Every pytest worker that starts a child pays once for the clean process. The files
that use it therefore share the ``forked_python_*`` xdist groups, so few workers
do. Keep each group short, because all of it waits for one worker.
"""

import asyncio
import multiprocessing
import os
import runpy
import signal
import sys
import tempfile
from collections.abc import Mapping
from functools import cache
from multiprocessing.connection import Connection, wait
from multiprocessing.context import ForkServerContext
from pathlib import Path

_PRELOADED = [
    "orchestrator.cli",
    "tests.integration.test_graph_run_driver",
    "tests.integration.test_graph_runner_e2e",
]


@cache
def python_context() -> ForkServerContext:
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload(_PRELOADED)
    return context


def _run(
    script: str | Path,
    argv: list[str],
    environment: dict[str, str],
    log: str,
    new_session: bool,
    started: Connection,
) -> None:
    if new_session:
        os.setsid()
    started.close()
    descriptor = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(descriptor, 1)
    os.dup2(descriptor, 2)
    os.close(descriptor)
    os.environ.clear()
    os.environ.update(environment)
    tempfile.tempdir = None  # chosen again from this process's own TMPDIR
    if isinstance(script, Path):
        sys.argv = [str(script), *argv]
        runpy.run_path(str(script), run_name="__main__")
    else:
        sys.argv = ["-c", *argv]
        exec(compile(script, "<child>", "exec"), {"__name__": "__main__"})


class ForkedPython:
    """One running child. ``script`` is source text, or the path of a file to run.

    ``returncode``, ``kill`` and ``wait`` match ``asyncio.subprocess.Process``.
    """

    def __init__(
        self,
        script: str | Path,
        *argv: str | Path,
        env: Mapping[str, str] | None = None,
        log: Path | None = None,
        new_session: bool = False,
    ) -> None:
        self._log = log
        environment = dict(os.environ if env is None else env)
        arguments = [str(value) for value in argv]
        started, child_end = python_context().Pipe(duplex=False)
        self._process = python_context().Process(
            target=_run,
            args=(script, arguments, environment, str(log or os.devnull), new_session, child_end),
            daemon=True,
        )
        with started:
            self._process.start()
            child_end.close()
            wait([started])  # the child closes its end once it leads its own session
        assert self._process.pid is not None
        self.pid: int = self._process.pid

    @property
    def returncode(self) -> int | None:
        return self._process.exitcode

    def kill(self) -> None:
        if self.returncode is None:
            os.kill(self.pid, signal.SIGKILL)

    async def wait(self) -> int:
        while (code := self.returncode) is None:
            await asyncio.sleep(0.005)
        return code

    def join(self, timeout: float) -> int:
        """``wait`` for a caller without an event loop."""
        self._process.join(timeout)
        if (code := self.returncode) is None:
            raise TimeoutError(f"child {self.pid} is still running")
        return code

    def output(self) -> str:
        return self._log.read_text(errors="replace") if self._log and self._log.exists() else ""
