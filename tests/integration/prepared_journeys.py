"""Open a real program run at a chosen point of its history.

`ProgramRun` plays the earlier steps through the pure kernel. `ProgramApp.adopt`
then stores that history, and the Git objects it names, for a run created over
the public API. Starting the run continues it exactly as a restarted server
would, so a test pays only for the steps it is about.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
import zlib

import yaml

from orchestrator.config import ProgramCommand, RoutineSource
from orchestrator.graph import EventEnvelope
from orchestrator.graph_runtime import GraphEventStore
from orchestrator.runners import ExecutionContext, ExecutionResult
from orchestrator.workflow import GraphRunFinalizer
from tests.integration.git_helpers import _commit_file, _init_repo
from tests.integration.test_graph_sequential_product_path import (
    _DecisionScriptedAgent,
    _JoinedHarness,
    _make_joined_harness,
    _RecordingFactory,
    _ScriptedAgent,
)
from tests.unit.graph_program_harness import Files, ProgramRun, commit_files

T = TypeVar("T")
Grade = Callable[[str, str, str], Awaitable[Any]]
Play = Callable[[ExecutionContext, Path, Grade], Awaitable[dict[str, Any] | None]]


class ScriptedRunner(_RecordingFactory):
    """Hands every agent step to one function: `play(context, checkout, grade)`.

    A data agent or planner returns its outputs. A worker or verifier returns
    nothing, having written files or graded each requirement.
    """

    def __init__(self, play: Play) -> None:
        super().__init__()
        self._play = play

    def _build_runner(self, *args: Any, **kwargs: Any) -> Any:
        assert self._building_context is not None
        if self._building_context.node_role in {"data_agent", "escalation_planner"}:
            return _DecisionScriptedAgent(self._answer, self.execution_contexts)
        return _ScriptedAgent(self._perform, self.execution_contexts)

    async def _answer(self, context: ExecutionContext) -> dict[str, Any]:
        outputs = await self._play(context, Path(context.working_dir), _no_grades)
        assert outputs is not None
        return outputs

    async def _perform(self, context: ExecutionContext, submit: Any, grade: Any) -> ExecutionResult:
        await self._play(context, Path(context.working_dir), grade)
        await submit()
        return ExecutionResult(success=True)


async def _no_grades(*_args: str) -> None:
    raise AssertionError("only a verifier may grade")


@dataclass
class ProgramApp:
    """One production app, one project, and one run of an installed program."""

    harness: _JoinedHarness
    routine: dict[str, Any]
    grant: bool
    run_id: str = ""
    adopted: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def path(self) -> str:
        return f"/api/runs/{self.run_id}"

    @property
    def body(self) -> dict[str, Any]:
        return {
            "repo_name": self.harness.repo.name,
            "branch": "main",
            "routine_id": self.routine["id"],
            "agent_runner_type": "codex_server",
            "agent_runner_config": {"model": "gpt-5.6-luna"},
        }

    async def authorized_body(self) -> dict[str, Any]:
        body = self.body
        if not self.grant:
            return body
        grant = await self.harness.client.post(
            "/api/runs/reliable-plan-qualification",
            json={"interaction_contract": "coding-v1", "launch": body},
        )
        assert grant.status_code == 201, grant.text
        return {**body, "reliable_plan_qualification_reference": grant.json()["reference"]}

    async def create(self, body: dict[str, Any] | None = None) -> None:
        created = await self.harness.client.post(
            "/api/runs", json=body or await self.authorized_body()
        )
        assert created.status_code == 201, created.text
        self.detail = created.json()
        self.run_id = self.detail["id"]

    async def adopt(self, history: ProgramRun) -> None:
        """Make this new run's accepted past equal to `history`."""
        app = self.harness.app
        await app.state.graph_worktree_preparer.prepare(self.run_id)
        await GraphRunFinalizer(app.state.session_factory).ensure_initial_baseline(self.run_id)
        write_snapshots(self.harness.repo, history.trees)
        await append_history(app.state.session_factory, self.run_id, history.events)
        # The shared checkout still holds what the last step left in it.
        worktree = Path((await self.get(""))["worktree_path"])
        for name, content in [*history.trees.values()][-1].items():
            (worktree / name).parent.mkdir(parents=True, exist_ok=True)
            (worktree / name).write_bytes(content)
        self.adopted = True

    async def start(self) -> None:
        if self.adopted:
            # Startup recovery hands a run that already has history to its driver.
            assert await self.harness.consumer.arm_graph_run(self.run_id)
            return
        started = await self.harness.client.post(self.path + "/start")
        assert started.status_code == 202, started.text
        await self.harness.drain_start(self.run_id)

    async def reach(self, moment: asyncio.Future[T]) -> T:
        """Start the run and return `moment`'s value. The driver may not stop first."""
        await self.start()
        driver = self.harness.consumer._graph_driver_tasks[self.run_id]
        await asyncio.wait({driver, moment}, return_when=asyncio.FIRST_COMPLETED)
        if not moment.done():
            detail = await self.get("")
            raise AssertionError((detail["status"], detail["last_error"], self.harness.outcomes))
        return moment.result()

    async def finish(self) -> dict[str, Any]:
        """Start the run, wait for its driver, and read it back."""
        await self.start()
        await self.harness.wait_driver(self.run_id)
        return await self.get("")

    async def get(self, suffix: str) -> dict[str, Any]:
        response = await self.harness.client.get(self.path + suffix)
        assert response.status_code == 200, response.text
        return response.json()

    async def events(self) -> list[EventEnvelope]:
        return await self.harness.events(self.run_id)


@asynccontextmanager
async def program_app(
    root: Path,
    play: Play,
    routine: dict[str, Any],
    commands: dict[str, Sequence[str]],
    *,
    specification: str = "",
) -> AsyncIterator[ProgramApp]:
    """Install `routine` and its approved `commands` in a disposable production app."""
    harness = await _make_joined_harness(
        root, None, scenario="program", factory_override=ScriptedRunner(play)
    )
    try:
        programs = root / "programs"
        programs.mkdir()
        _init_repo(programs)
        _commit_file(
            programs, f"{routine['id']}.yaml", yaml.safe_dump({"routine": routine}), "Install"
        )
        if specification:
            _commit_file(harness.repo, "SPEC.md", specification, "Goal")
        state = harness.app.state
        state.routine_dirs = [(programs, RoutineSource.LOCAL)]
        state.global_config.program_commands = {
            name: ProgramCommand(argv=list(argv)) for name, argv in commands.items()
        }
        yield ProgramApp(harness, routine, grant=routine["graph"].get("preset") == "coding-v1")
    finally:
        await harness.close()


async def append_history(sessions: Any, run_id: str, events: Sequence[EventEnvelope]) -> None:
    async with sessions() as session:
        await GraphEventStore(session).append_events(run_id, 0, list(events))
        await session.commit()


def write_snapshots(repo: Path, trees: dict[str, Files]) -> None:
    """Store each accepted snapshot as the commit and ref its history names."""
    git = repo / ".git"
    for snapshot_id, files in trees.items():
        commit, _tree, objects = commit_files(snapshot_id, files)
        for oid, raw in objects.items():
            path = git / "objects" / oid[:2] / oid[2:]
            if not path.exists():
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(zlib.compress(raw))
        ref = git / "refs/orchestrator/snapshots" / snapshot_id
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(commit + "\n")
