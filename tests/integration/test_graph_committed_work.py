"""An agent that commits its work must end up where one that does not would.

Agents are told not to commit, and nothing stops them. ``git status`` compares with
HEAD, so a commit empties it. These tests run whole executions with an agent that
commits, and with files that an earlier task left uncommitted in the worktree.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config.enums import AgentRunnerType
from orchestrator.config.models import RoutineConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    EventEnvelope,
    candidate_inspection_from_file_state,
    execution_attempts_view,
    file_state_records_view,
    node_states_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    OutboxDispatcher,
    seed_run,
)
from orchestrator.runners import AgentRunner
from orchestrator.runners.types import (
    AgentMetadataCallback,
    AgentRunnerInfo,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    RunnerExecutionCloseCapability,
    RunnerExecutionCloseDelivery,
    RunnerExecutionCloseRequest,
    RunnerRuntimeObservationCapability,
    SubmitCallback,
)
from tests.git_repositories import git, start_repo

pytestmark = pytest.mark.slow

RUN_ID = "committed-work"
WORKER = "worker-step-1-task-1"

Attempt = Callable[[Path, SubmitCallback], Awaitable[bool]]


class _Clock:
    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)


class _Ids:
    def __init__(self) -> None:
        self._next = 0

    def next_id(self, prefix: str = "") -> str:
        self._next += 1
        return f"{prefix}-{self._next}"


class _Agent:
    """Run one scripted attempt per execution. It returns whether it succeeded."""

    def __init__(self, *attempts: Attempt) -> None:
        self._attempts = iter(attempts)
        self._close_request_id: str | None = None

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="scripted",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning", reason="the executor awaits this runner"
            ),
        )

    @property
    def execution_close_capability(self) -> RunnerExecutionCloseCapability:
        return RunnerExecutionCloseCapability(
            supported=True,
            timeout_seconds=180,
            scope="owned_turn",
            observation="terminal_notification",
        )

    async def request_execution_close(
        self, request: RunnerExecutionCloseRequest
    ) -> RunnerExecutionCloseDelivery:
        self._close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"scripted:{request.execution_id}",
            disposition="stop_sent",
        )

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: ChecklistUpdateCallback,
        on_submit: SubmitCallback,
        on_output: LogLineCallback | None = None,
        on_grade: GradeCallback | None = None,
        on_agent_metadata: AgentMetadataCallback | None = None,
        on_escalation: EscalationCallback | None = None,
    ) -> ExecutionResult:
        succeeded = await next(self._attempts)(Path(context.working_dir), on_submit)
        return ExecutionResult(
            success=succeeded,
            completion_cause="terminal_answer_completed" if succeeded else None,
            completion_close_request_id=self._close_request_id,
        )

    async def cancel(self) -> None:
        return None


class _Factory:
    def __init__(self, agent: AgentRunner) -> None:
        self._agent = agent

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
        return self._agent


class _Run:
    """One worker task whose write scope is ``src``."""

    def __init__(
        self,
        repo: Path,
        sessions: async_sessionmaker[AsyncSession],
        controller: GraphController,
        new_executor: Callable[[], GraphDispatchExecutor],
    ) -> None:
        self.repo = repo
        self.controller = controller
        self.new_executor = new_executor
        self._sessions = sessions
        self._executor = new_executor()
        self._dispatcher = OutboxDispatcher(sessions, self._executor, _Clock())

    async def execute_next(self) -> None:
        await self.controller.handle_command(
            RUN_ID,
            await self.controller.current_position(RUN_ID),
            "schedule_tick",
            {"lease_seconds": 60, "max_grants": 1},
        )
        await self._dispatcher.dispatch_pending()
        await self._executor.wait_for_all()

    async def recover(self) -> None:
        await self._dispatcher.dispatch_pending(
            run_id=RUN_ID, allowed_kinds=frozenset({"runner_recovery"})
        )

    async def events(self) -> list[EventEnvelope]:
        async with self._sessions() as session:
            return await GraphEventStore(session).read_run(RUN_ID)

    async def only(self, event_type: str) -> EventEnvelope:
        (event,) = [event for event in await self.events() if event.event_type == event_type]
        return event

    async def worker_state(self) -> str:
        return node_states_view(await self.controller.read_projection(RUN_ID))[WORKER]


StartRun = Callable[..., Awaitable[_Run]]


@pytest.fixture
async def sessions(
    tmp_path: Path,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine: AsyncEngine = create_engine(tmp_path / "graph.db")
    await init_db(engine)
    yield create_session_factory(engine)
    await engine.dispose()


@pytest.fixture
def start_run(tmp_path: Path, sessions: async_sessionmaker[AsyncSession]) -> StartRun:
    async def start(*attempts: Attempt) -> _Run:
        repo = tmp_path / "repo"
        (repo / "src").mkdir(parents=True)
        start_repo(repo)
        (repo / "README.md").write_text("start\n")
        (repo / "outside.py").write_text("start\n")
        (repo / "src" / "edited.py").write_text("start\n")
        (repo / "src" / "deleted.py").write_text("start\n")
        _commit_all(repo)
        # What an accepted earlier task leaves behind: the run commits only at its end.
        (repo / "README.md").write_text("earlier task\n")
        (repo / "earlier.txt").write_text("earlier task\n")
        clock, ids = _Clock(), _Ids()
        await seed_run(sessions, _routine(), run_id=RUN_ID, clock=clock, id_gen=ids)
        controller = GraphController(sessions, clock, ids, auto_dispatch=False)
        for command in ("accept_run", "start"):
            await controller.handle_command(
                RUN_ID, await controller.current_position(RUN_ID), command
            )
        agents = _Factory(_Agent(*attempts))

        def new_executor() -> GraphDispatchExecutor:
            return GraphDispatchExecutor(
                sessions,
                controller,
                agents,
                worktree_path=repo,
                artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
            )

        return _Run(repo, sessions, controller, new_executor)

    return start


def _routine() -> RoutineConfig:
    task = {
        "id": "task-1",
        "title": "Change the source",
        "task_context": "Produce one implementation candidate.",
        "implementation_paths": ["src"],
        "requirements": [{"id": "req-1", "desc": "Requirement passes."}],
    }
    return RoutineConfig.model_validate(
        {
            "id": "committed-work",
            "name": "Committed work",
            "steps": [{"id": "step-1", "title": "Step 1", "tasks": [task]}],
        }
    )


def _commit_all(repo: Path) -> None:
    git(["add", "-A"], cwd=repo)
    git(["commit", "-qm", "work"], cwd=repo)


def _change_source(repo: Path) -> None:
    (repo / "src" / "edited.py").write_text("changed\n")
    (repo / "src" / "deleted.py").unlink()
    (repo / "src" / "added.py").write_text("added\n")


def _files(repo: Path) -> dict[str, str]:
    return {
        path.relative_to(repo).as_posix(): path.read_text()
        for path in sorted(repo.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(repo).parts
    }


@pytest.mark.asyncio
async def test_next_attempt_starts_without_the_commits_of_a_failed_one(
    start_run: StartRun,
) -> None:
    found: list[dict[str, str]] = []

    async def fails(repo: Path, submit: SubmitCallback) -> bool:
        found.append(_files(repo))
        _change_source(repo)
        _commit_all(repo)
        return False

    async def looks(repo: Path, submit: SubmitCallback) -> bool:
        found.append(_files(repo))
        return False

    run = await start_run(fails, looks)
    await run.execute_next()
    await run.recover()
    await run.execute_next()

    assert found[1] == found[0]


@pytest.mark.asyncio
async def test_committed_edit_outside_the_write_scope_is_refused(start_run: StartRun) -> None:
    async def strays(repo: Path, submit: SubmitCallback) -> bool:
        _change_source(repo)
        (repo / "outside.py").write_text("changed\n")
        _commit_all(repo)
        await submit()
        return True

    run = await start_run(strays)
    await run.execute_next()

    refusal = await run.only("callback_rejected_conflict")
    assert refusal.payload["reason"] == (
        "file_state path outside lease write authority at index 1: outside.py"
    )
    assert await run.worker_state() != "completed"


@pytest.mark.asyncio
async def test_committing_an_earlier_tasks_files_does_not_count_as_changing_them(
    start_run: StartRun,
) -> None:
    async def works(repo: Path, submit: SubmitCallback) -> bool:
        _change_source(repo)
        _commit_all(repo)
        await submit()
        return True

    run = await start_run(works)
    await run.execute_next()

    accepted = await run.only("file_state_accepted")
    assert {entry["path"]: entry.get("status") for entry in accepted.payload["paths"]} == {
        "src/added.py": None,
        "src/deleted.py": ".D",
        "src/edited.py": ".M",
    }
    assert await run.worker_state() == "completed"

    # The verifier reads this record.
    projection = await run.controller.read_projection(RUN_ID)
    (record,) = file_state_records_view(projection).values()
    inspection = candidate_inspection_from_file_state(record)
    assert inspection is not None
    assert {entry.path: entry.utf8_text for entry in inspection.entries} == {
        "README.md": "earlier task\n",
        "earlier.txt": "earlier task\n",
        "src/added.py": "added\n",
        "src/deleted.py": None,
        "src/edited.py": "changed\n",
    }


@pytest.mark.asyncio
async def test_commit_after_submitting_the_same_files_is_not_a_change(
    start_run: StartRun,
) -> None:
    async def commits_late(repo: Path, submit: SubmitCallback) -> bool:
        _change_source(repo)
        await submit()
        _commit_all(repo)
        return True

    run = await start_run(commits_late)
    await run.execute_next()

    assert "runner_boundary_mismatch" not in {event.event_type for event in await run.events()}
    assert await run.worker_state() == "completed"


@pytest.mark.asyncio
async def test_restarted_server_lists_the_same_changes(start_run: StartRun) -> None:
    async def works(repo: Path, submit: SubmitCallback) -> bool:
        _change_source(repo)
        _commit_all(repo)
        await submit()
        return True

    run = await start_run(works)
    await run.execute_next()

    projection = await run.controller.read_projection(RUN_ID)
    (attempt,) = execution_attempts_view(projection).values()
    # A new process knows what the baseline listed from the run's history alone.
    restarted = run.new_executor()
    context = await restarted._reattached_execution_context(RUN_ID, attempt)
    again = await restarted._completion._services.capture_runner_boundary(context, label="recovery")

    assert again.boundary_hash == attempt.final_boundary_hash
    assert {entry["path"] for entry in again.entries} >= {"src/added.py", "README.md"}


@pytest.mark.asyncio
async def test_changes_that_no_recovery_event_can_list_are_undone(start_run: StartRun) -> None:
    # The request would fit into an event. The completion names every path twice.
    await _undo_many_files(start_run, files=30)


@pytest.mark.asyncio
async def test_changes_that_no_boundary_can_list_are_undone(start_run: StartRun) -> None:
    await _undo_many_files(start_run, files=500)


@pytest.mark.asyncio
async def test_many_changes_after_submitting_are_undone(start_run: StartRun) -> None:
    await _undo_many_files(start_run, files=30, submit_first=True)


async def _undo_many_files(start_run: StartRun, *, files: int, submit_first: bool = False) -> None:
    """An event holds 32 KiB and a boundary 256 KiB. Long paths fill both quickly."""
    folder = Path("src", *(letter * 200 for letter in "abc"))
    found: list[dict[str, str]] = []

    async def works(repo: Path, submit: SubmitCallback) -> bool:
        found.append(_files(repo))
        if submit_first:
            await submit()
        (repo / folder).mkdir(parents=True)
        for number in range(files):
            (repo / folder / f"{number}.py").write_text("changed\n")
        _commit_all(repo)
        return submit_first

    run = await start_run(works)
    await run.execute_next()
    await run.recover()

    recovery = await run.only("runner_recovery_requested")
    assert recovery.payload["recovery_scope"] == "full_baseline"
    assert _files(run.repo) == found[0]
    assert await run.worker_state() == "ready"
