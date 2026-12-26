"""What a restarted server does with conflict-resolution jobs that were running."""

import asyncio
from pathlib import Path
from typing import Any, Literal

from httpx import AsyncClient

from orchestrator.config.enums import AgentRunnerType
from orchestrator.graph_runtime import GraphConflictResolutionJobs
from orchestrator.runners import (
    AgentRunnerInfo,
    ExecutionContext,
    ExecutionResult,
    RunnerRuntimeObservationCapability,
)
from tests.integration.git_helpers import _commit_file
from tests.integration.graph_merge_setup import create_paused_graph_run
from tests.integration.signal_helpers import DrainFn


class _EndlessRunner:
    """Reports the process it was given, then works until it is cancelled."""

    def __init__(
        self, mode: Literal["host_process", "non_process_owning"], pid: int | None
    ) -> None:
        self._mode: Literal["host_process", "non_process_owning"] = mode
        self._pid = pid
        self.working = asyncio.Event()

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="endless conflict resolver",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode=self._mode, reason="Scripted for a restart"
            ),
        )

    async def execute(
        self,
        context: ExecutionContext,
        _on_checklist_update: Any,
        _on_submit: Any,
        *,
        on_agent_metadata: Any,
    ) -> ExecutionResult:
        if self._pid is not None:
            await on_agent_metadata({"pid": self._pid})
        else:
            await on_agent_metadata({"session": "no process here"})
        self.working.set()
        await asyncio.Event().wait()
        return ExecutionResult(success=True)

    async def cancel(self) -> None:
        return None

    def get_quota(self, _fetcher: Any = None) -> None:
        return None


async def test_restart_stops_the_reported_runner_and_reserves_an_unknown_one(
    client_with_repo: tuple[AsyncClient, Path, DrainFn],
    _shared_app_fixture: tuple[AsyncClient, DrainFn, Path, Path, Any],
) -> None:
    client, repo, _ = client_with_repo
    app = _shared_app_fixture[4]
    run = await create_paused_graph_run(app, client, repo)
    worktree = Path(run["worktree_path"])
    _commit_file(worktree, "conflict.py", "x = 'run'\n", "Run: add file")
    _commit_file(repo, "conflict.py", "x = 'main'\n", "Main: add file")
    merge = await client.post(f"/api/runs/{run['id']}/back-merge")
    assert merge.json()["status"] == "conflicts"
    conflicted = (worktree / "conflict.py").read_text()
    route = f"/api/runs/{run['id']}/review/conflicts/agent-resolve"
    dead_servers: list[GraphConflictResolutionJobs] = []

    async def interrupted(
        mode: Literal["host_process", "non_process_owning"], pid: int | None = None
    ) -> dict[str, Any]:
        """Queue a job, lose the server while it runs, and start the next server."""
        queued = await client.post(route, json={"agent_runner_type": "cli_subprocess"})
        assert queued.status_code == 202
        runner = _EndlessRunner(mode, pid)
        lost = GraphConflictResolutionJobs(
            app.state.session_factory, runner_factory=lambda _type, _config, _run: runner
        )
        dead_servers.append(lost)
        assert await lost.dispatch_one() is not None
        await asyncio.wait_for(runner.working.wait(), 5)
        job_url = f"{route}/{queued.json()['job_id']}"
        assert (await client.get(job_url)).json()["status"] == "running"

        await GraphConflictResolutionJobs(app.state.session_factory).recover_interrupted()
        return (await client.get(job_url)).json()

    process = await asyncio.create_subprocess_exec("sleep", "60")
    try:
        stopped = await interrupted("host_process", process.pid)
        assert stopped["status"] == "failed"
        assert stopped["error"]
        assert await asyncio.wait_for(process.wait(), 5) != 0

        # The worktree is free again, so the next request is accepted.
        in_process = await interrupted("non_process_owning")
        assert in_process["status"] == "failed"

        # A host runner that never named its process may still be writing.
        unknown = await interrupted("host_process")
        assert unknown["status"] == "recovery_needed"
        assert unknown["error"]
        again = await client.post(route, json={"agent_runner_type": "cli_subprocess"})
        assert again.status_code == 409
        assert (worktree / "conflict.py").read_text() == conflicted
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        for server in dead_servers:
            await server.stop()
