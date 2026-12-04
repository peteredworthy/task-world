from __future__ import annotations

import asyncio
import subprocess
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from orchestrator.api.app import create_app
from orchestrator.config.enums import AgentRunnerType, RunStatus
from orchestrator.config.models import RoutineConfig
from orchestrator.db import (
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    GraphEventStore,
    GraphRunLifecycleService,
    RunnerOwnedProcessRegistry,
    read_graph_lifecycle_view,
)
from orchestrator.runners import AgentRunner, OutputBatcher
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
from orchestrator.state.factory import create_run_from_routine
from orchestrator.workflow import (
    AgentOutputEvent,
    SignalConsumer,
    WorkflowService,
)
from orchestrator.workflow.graph_driver import GraphRunDriver

pytestmark = pytest.mark.slow


class FakeConnectionManager:
    """Records broadcast events without a real WebSocket server."""

    def __init__(self) -> None:
        self.events: list[AgentOutputEvent] = []

    async def broadcast_event(self, event: object) -> None:
        if isinstance(event, AgentOutputEvent):
            self.events.append(event)


class FixedClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: int) -> None:
        self._now += timedelta(seconds=seconds)


class SequentialIds:
    def __init__(self) -> None:
        self._next = 1

    def next_id(self, prefix: str = "") -> str:
        value = f"{prefix}-{self._next}"
        self._next += 1
        return value


class AgentFactory:
    def __init__(
        self,
        agents: dict[str, AgentRunner],
        dispatch_contexts: list[GraphDispatchContext] | None = None,
    ) -> None:
        self._agents = agents
        self._dispatch_contexts = dispatch_contexts

    def create_runner(self, context: GraphDispatchContext) -> AgentRunner:
        if self._dispatch_contexts is not None:
            self._dispatch_contexts.append(context)
        return self._agents[context.node_kind]


class OutputAgent:
    def __init__(self, lines: list[str], grade: str | None = None) -> None:
        self._lines = lines
        self._grade = grade
        self.close_request_id: str | None = None
        self.prompts: list[str] = []

    @property
    def info(self) -> AgentRunnerInfo:
        return AgentRunnerInfo(
            agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
            name="output",
            runtime_observation=RunnerRuntimeObservationCapability(
                mode="non_process_owning",
                reason="scripted in-process runner is awaited by the executor",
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
        self.close_request_id = request.close_request_id
        return RunnerExecutionCloseDelivery(
            execution_id=request.execution_id,
            close_request_id=request.close_request_id,
            transport_session_id=f"output:{request.execution_id}",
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
        self.prompts.append(context.prompt)
        if on_output is not None:
            await on_output(self._lines)
        if self._grade is not None and on_grade is not None:
            await on_grade("req-1", self._grade, None)
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause="terminal_answer_completed",
            completion_close_request_id=self.close_request_id,
        )

    async def cancel(self) -> None:
        return None


class ClarificationAgent(OutputAgent):
    def __init__(self) -> None:
        super().__init__([])
        self.prompts: list[str] = []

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
        self.prompts.append(context.prompt)
        assert context.clarification_callback is not None
        if len(self.prompts) == 1:
            (Path(context.working_dir) / "clarification-draft.txt").write_text("rough draft\n")
            await context.clarification_callback("Which audience should see the task detail?")
            return ExecutionResult(success=True, completion_cause="terminal_answer_completed")
        assert "Which audience should see the task detail?" in context.prompt
        assert "Only workspace members" in context.prompt
        assert (
            Path(context.working_dir) / "clarification-draft.txt"
        ).read_text() == "rough draft\n"
        await on_submit()
        return ExecutionResult(
            success=True,
            completion_cause="terminal_answer_completed",
            completion_close_request_id=self.close_request_id,
        )

    async def request_terminal_answer_completion(self) -> None:
        return None


class RetryAfterClarificationAgent(ClarificationAgent):
    """Fail once after the answer so a later worker attempt sees it again."""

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
        if len(self.prompts) == 1:
            self.prompts.append(context.prompt)
            return ExecutionResult(success=False)
        return await super().execute(
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )


class DelayedClarificationAgent(ClarificationAgent):
    def __init__(self) -> None:
        super().__init__()
        self.callback_returned = asyncio.Event()
        self.release = asyncio.Event()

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
        del on_checklist_update, on_submit, on_output, on_grade, on_agent_metadata, on_escalation
        assert context.clarification_callback is not None
        await context.clarification_callback("Which audience should see the task detail?")
        self.callback_returned.set()
        await self.release.wait()
        (Path(context.working_dir) / "late-clarification-write.txt").write_text(
            "writer remained active after callback\n"
        )
        return ExecutionResult(success=True)


class PausedBuilderAgent(OutputAgent):
    def __init__(self) -> None:
        super().__init__([])
        self.started = asyncio.Event()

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
        draft = Path(context.working_dir) / "paused-draft.txt"
        if not self.started.is_set():
            draft.write_text("work before pause\n")
            self.started.set()
            await asyncio.Future[None]()
        assert draft.read_text() == "work before pause\n"
        return await super().execute(
            context,
            on_checklist_update,
            on_submit,
            on_output,
            on_grade,
            on_agent_metadata,
            on_escalation,
        )


@pytest.fixture
async def file_db(
    tmp_path: Path,
) -> AsyncGenerator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]], None]:
    engine = create_engine(tmp_path / "graph-activity.db")
    await init_db(engine)
    yield engine, create_session_factory(engine)
    await engine.dispose()


def _routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "graph-activity",
            "name": "Graph Activity",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Emit output",
                            "task_context": "Emit one output line.",
                            "requirements": [{"id": "req-1", "desc": "Output is visible."}],
                            "verifier": {
                                "rubric": [
                                    {
                                        "id": "req-1",
                                        "text": "Does output remain visible?",
                                    }
                                ]
                            },
                        }
                    ],
                }
            ],
        }
    )


def _init_repo(path: Path) -> None:
    path.mkdir()
    (path / "README.md").write_text("# tmp repo\n")
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "add", "README.md"], cwd=path, check=True, capture_output=True, text=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )


async def _create_service(session: AsyncSession) -> WorkflowService:
    return WorkflowService(session)


async def _create_run(
    session_factory: async_sessionmaker[AsyncSession],
    routine: RoutineConfig,
    *,
    run_id: str,
    repo: Path,
) -> None:
    run = create_run_from_routine(routine, repo_name=repo.name, source_branch="main")
    run.id = run_id
    run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
    run.worktree_path = str(repo)
    run.agent_runner_type = AgentRunnerType.CODEX_SERVER
    async with session_factory() as session:
        await WorkflowService(session).create_run(run)


def _driver(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    repo: Path,
    agents: dict[str, AgentRunner],
    on_agent_output: Any,
    dispatch_contexts: list[GraphDispatchContext] | None = None,
    process_registry: RunnerOwnedProcessRegistry | None = None,
) -> GraphRunDriver:
    clock = FixedClock()
    ids = SequentialIds()

    def runtime_builder(
        session_factory_arg: async_sessionmaker[AsyncSession],
        clock_arg: Any,
        id_gen_arg: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: Any,
        on_agent_output: Any = None,
        process_registry: RunnerOwnedProcessRegistry | None = None,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        controller = GraphController(
            session_factory_arg, clock_arg, id_gen_arg, auto_dispatch=False
        )
        executor = GraphDispatchExecutor(
            session_factory_arg,
            controller,
            AgentFactory(agents, dispatch_contexts),
            worktree_path=repo,
            artifact_store=artifact_store,
            on_agent_output=on_agent_output,
            process_registry=process_registry,
        )
        return controller, executor

    return GraphRunDriver(
        session_factory,
        _create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
        on_agent_output=on_agent_output,
        process_registry=process_registry,
    )


async def _activity_events(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: str,
) -> list[dict[str, Any]]:
    async with session_factory() as session:
        store = create_wired_event_store_v2(session)
        return await store.get_events_paginated(
            run_id,
            limit=100,
            event_type="agent_output",
        )


@pytest.mark.asyncio
async def test_graph_run_emits_agent_output_activity_events(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, session_factory = file_db
    repo = tmp_path / "repo-graph-output"
    _init_repo(repo)
    run_id = "graph-output"
    await _create_run(session_factory, _routine(), run_id=run_id, repo=repo)
    batcher = OutputBatcher(session_factory=session_factory)

    async def on_agent_output(context: GraphDispatchContext, lines: list[str]) -> None:
        task_id = str(
            context.node_payload.get("task_id")
            or context.node_payload.get("task_region_id")
            or context.node_id
        )
        attempt_num = int(context.node_payload.get("attempt_number") or 1)
        for line in lines:
            await batcher.add_line(context.run_id, task_id, attempt_num, line)

    driver = _driver(
        session_factory,
        repo=repo,
        agents={
            "worker": OutputAgent(["worker line"]),
            "verifier": OutputAgent(["verifier line"], grade="A"),
        },
        on_agent_output=on_agent_output,
    )

    await driver.run(run_id)

    await batcher.flush_immediate()

    events = await _activity_events(session_factory, run_id)
    assert [event["event_type"] for event in events] == ["agent_output", "agent_output"]
    assert [event["payload"]["lines"] for event in events] == [
        ["worker line"],
        ["verifier line"],
    ]
    assert {event["payload"]["task_id"] for event in events} == {"task-1"}
    assert {event["payload"]["attempt_num"] for event in events} == {1}


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_graph_clarification_creates_pending_action_and_resumed_prompt_decision(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    engine, session_factory = file_db
    repo = tmp_path / "repo-graph-clarification"
    _init_repo(repo)
    run_id = "graph-clarification"
    await _create_run(session_factory, _routine(), run_id=run_id, repo=repo)
    worker = RetryAfterClarificationAgent()
    verifier = OutputAgent([], grade="A")
    dispatch_contexts: list[GraphDispatchContext] = []
    driver = _driver(
        session_factory,
        repo=repo,
        agents={
            "worker": worker,
            "verifier": verifier,
        },
        on_agent_output=None,
        dispatch_contexts=dispatch_contexts,
    )

    await driver.run(run_id)

    # The graph driver must leave the durable clarification PAUSE to the
    # signal consumer instead of racing it with a direct graph_blocked pause.
    async with session_factory() as session:
        before_consumer = await WorkflowService(session).get_run(run_id)
    # Graph lifecycle is authoritative; the compatibility workflow row does
    # not mirror graph-active state.
    assert before_consumer.status == RunStatus.DRAFT
    assert before_consumer.pause_reason is None

    async def idle_graph_runner(_run_id: str) -> None:
        return

    consumer = SignalConsumer(
        session_factory,
        _create_service,
        poll_interval=0.01,
        graph_runner=idle_graph_runner,
    )
    await consumer.start()
    try:
        for _ in range(100):
            async with session_factory() as session:
                paused = await read_graph_lifecycle_view(session, run_id)
            if paused.status == RunStatus.PAUSED.value:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("clarification PAUSE signal was not consumed")
    finally:
        await consumer.stop()

    async with session_factory() as session:
        view = await read_graph_lifecycle_view(session, run_id)
        assert view.status == RunStatus.PAUSED.value
        assert view.pause_reason == "awaiting_user_input"

    assert engine.url.database is not None
    app = create_app(db_path=engine.url.database)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            pending_response = await client.get(f"/api/runs/{run_id}/pending-actions")
            assert pending_response.status_code == 200
            actions = pending_response.json()
            assert len(actions) == 1
            runtime_task_id = actions[0]["task_id"]
            assert runtime_task_id == "task-1"
            request = actions[0]["clarification_request"]
            question = request["questions"][0]
            history_response = await client.get(
                f"/api/runs/{run_id}/tasks/{runtime_task_id}/clarifications"
            )
            assert history_response.status_code == 200
            assert len(history_response.json()["items"]) == 1
            answer_response = await client.post(
                f"/api/runs/{run_id}/tasks/{runtime_task_id}/clarifications/{request['id']}/respond",
                json={
                    "answers": [
                        {"question_id": question["id"], "free_text": "Only workspace members"}
                    ]
                },
            )
            assert answer_response.status_code == 200
            assert answer_response.json()["new_status"] == "building"
            repeated_answer = await client.post(
                f"/api/runs/{run_id}/tasks/{runtime_task_id}/clarifications/{request['id']}/respond",
                json={
                    "answers": [
                        {"question_id": question["id"], "free_text": "A different audience"}
                    ]
                },
            )
            assert repeated_answer.status_code == 409
            answered_history = await client.get(
                f"/api/runs/{run_id}/tasks/{runtime_task_id}/clarifications"
            )
            assert answered_history.status_code == 200
            assert (
                answered_history.json()["items"][0]["response"]["answers"][0]["free_text"]
                == "Only workspace members"
            )
    finally:
        await app.state.engine.dispose()

    # A stopped consumer cannot process newly enqueued signals. Use a fresh
    # consumer to apply the continuation without starting its polling loop.
    continuation_consumer = SignalConsumer(
        session_factory,
        _create_service,
        poll_interval=0.01,
        graph_runner=idle_graph_runner,
    )
    await continuation_consumer._process_run(run_id)

    await driver.run(run_id)

    async with session_factory() as session:
        completed = await read_graph_lifecycle_view(session, run_id)
        graph_events = await GraphEventStore(session).read_run(run_id)
        run = await WorkflowService(session).get_run(run_id)
    assert completed.status == RunStatus.COMPLETED.value
    assert "_compressed_decisions_by_task" not in run.config
    assert len(worker.prompts) == 3
    assert all(
        "Which audience should see the task detail?" in prompt
        and "Only workspace members" in prompt
        for prompt in worker.prompts[1:]
    )
    assert len(verifier.prompts) == 1
    assert "human_clarification_decisions" in verifier.prompts[0]
    assert "Only workspace members" in verifier.prompts[0]
    answered_contexts = [
        context for context in dispatch_contexts if context.clarification_decisions
    ]
    assert {context.node_kind for context in answered_contexts} == {"worker", "verifier"}
    retry_context = next(
        context
        for context in answered_contexts
        if context.node_kind == "worker" and context.node_payload.get("attempt_number") == 2
    )
    assert retry_context.clarification_decisions
    assert len({context.runtime_task_id for context in answered_contexts}) == 1
    assert all(
        context.clarification_decisions
        == (
            {
                "question": "Which audience should see the task detail?",
                "decision": "Only workspace members",
                "rationale": "",
            },
        )
        for context in answered_contexts
    )
    assert not any(event.event_type == "agent_died" for event in graph_events)
    assert {"clarification_requested", "clarification_answered"} <= {
        event.event_type for event in graph_events
    }
    assert sum(event.event_type == "clarification_answered" for event in graph_events) == 1
    request_event = next(
        event for event in graph_events if event.event_type == "clarification_requested"
    )
    answer_event = next(
        event for event in graph_events if event.event_type == "clarification_answered"
    )
    assert request_event.payload["task_id"] == "task-1"
    assert request_event.payload["node_id"] == answer_event.payload["node_id"]
    clarification_rearm = next(
        event
        for event in graph_events
        if event.event_type == "node_state_changed"
        and event.payload.get("trigger") == "task_builder_resumed"
    )
    assert clarification_rearm.payload["new_state"] == "planned"
    (checkpoint,) = [
        event for event in graph_events if event.event_type == "task_builder_checkpointed"
    ]
    assert checkpoint.payload["reason"] == "awaiting_user_input"
    assert checkpoint.payload["revision"] == 1
    assert checkpoint.payload["changed_paths"] == ["clarification-draft.txt"]


@pytest.mark.asyncio
async def test_clarification_recovery_waits_for_in_process_writer_exit(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "repo-delayed-clarification"
    _init_repo(repo)
    run_id = "graph-delayed-clarification"
    await _create_run(sessions, _routine(), run_id=run_id, repo=repo)
    worker = DelayedClarificationAgent()
    driver = _driver(
        sessions,
        repo=repo,
        agents={"worker": worker, "verifier": OutputAgent([], grade="A")},
        on_agent_output=None,
    )

    drive = asyncio.create_task(driver.run(run_id))
    try:
        await asyncio.wait_for(worker.callback_returned.wait(), timeout=10)
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
        assert not any(event.event_type == "task_builder_checkpointed" for event in events)
        assert not (repo / "late-clarification-write.txt").exists()
    finally:
        worker.release.set()
    await asyncio.wait_for(drive, timeout=20)
    assert (repo / "late-clarification-write.txt").read_text() == (
        "writer remained active after callback\n"
    )
    async with sessions() as session:
        events = await GraphEventStore(session).read_run(run_id)
    (checkpoint,) = [event for event in events if event.event_type == "task_builder_checkpointed"]
    assert checkpoint.payload["changed_paths"] == ["late-clarification-write.txt"]
    assert not any(event.event_type == "runner_recovery_requested" for event in events)


@pytest.mark.asyncio
@pytest.mark.graph_qualification
async def test_operator_pause_and_resume_preserve_the_active_build_checkpoint(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    _, sessions = file_db
    repo = tmp_path / "repo-operator-paused-builder"
    _init_repo(repo)
    run_id = "graph-operator-paused-builder"
    await _create_run(sessions, _routine(), run_id=run_id, repo=repo)
    worker = PausedBuilderAgent()
    registry = RunnerOwnedProcessRegistry()
    driver = _driver(
        sessions,
        repo=repo,
        agents={"worker": worker, "verifier": OutputAgent([], grade="A")},
        on_agent_output=None,
        process_registry=registry,
    )

    async def idle_graph_runner(_run_id: str) -> None:
        return

    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_runner=idle_graph_runner,
        graph_execution_quiescence_preparer=registry.prepare_run_quiescence,
        graph_execution_quiescer=registry.quiesce_run,
        graph_safe_effect_drainer=driver.quiesce_run,
        graph_owner_checker=registry.has_run_owners,
    )
    running = asyncio.create_task(driver.run(run_id))
    try:
        await asyncio.wait_for(worker.started.wait(), timeout=10)
        async with sessions() as session:
            await GraphRunLifecycleService(session).pause_run(run_id)
        await consumer._process_run(run_id)
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    assert (repo / "paused-draft.txt").read_text() == "work before pause\n"
    async with sessions() as session:
        paused = await read_graph_lifecycle_view(session, run_id)
        assert paused.status == "paused"
        assert paused.pause_reason == "manual_pause"
        await GraphRunLifecycleService(session).resume_run(run_id)
    await consumer._process_run(run_id)
    await driver.run(run_id)

    async with sessions() as session:
        events = await GraphEventStore(session).read_run(run_id)
        assert (await read_graph_lifecycle_view(session, run_id)).status == "completed"
    (checkpoint,) = [event for event in events if event.event_type == "task_builder_checkpointed"]
    assert (checkpoint.payload["reason"], checkpoint.payload["revision"]) == ("operator_pause", 1)
    assert not any(event.event_type == "task_revision_opened" for event in events)


@pytest.mark.asyncio
async def test_graph_run_broadcasts_output_via_connection_manager(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Graph-carrier agent output is broadcast live via connection_manager, not only after the node ends."""
    _, session_factory = file_db
    repo = tmp_path / "repo-graph-broadcast"
    _init_repo(repo)
    run_id = "graph-broadcast"
    await _create_run(session_factory, _routine(), run_id=run_id, repo=repo)

    mgr = FakeConnectionManager()
    batcher = OutputBatcher(session_factory=session_factory, connection_manager=mgr)

    async def on_agent_output(context: GraphDispatchContext, lines: list[str]) -> None:
        task_id = str(
            context.node_payload.get("task_id")
            or context.node_payload.get("task_region_id")
            or context.node_id
        )
        attempt_num = int(context.node_payload.get("attempt_number") or 1)
        for line in lines:
            await batcher.add_line(
                context.run_id, task_id, attempt_num, line, node_id=context.node_id
            )

    driver = _driver(
        session_factory,
        repo=repo,
        agents={
            "worker": OutputAgent(["worker live line"]),
            "verifier": OutputAgent(["verifier live line"], grade="A"),
        },
        on_agent_output=on_agent_output,
    )

    await driver.run(run_id)
    await batcher.flush_immediate()

    # Both worker and verifier output must have been broadcast via the connection_manager
    assert len(mgr.events) == 2
    broadcasted_lines = [e.lines for e in mgr.events]
    assert ["worker live line"] in broadcasted_lines
    assert ["verifier live line"] in broadcasted_lines


@pytest.mark.asyncio
async def test_graph_broadcast_events_carry_node_id(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Broadcast agent_output events include node_id so output is attributed to the producing graph node."""
    _, session_factory = file_db
    repo = tmp_path / "repo-graph-node-id"
    _init_repo(repo)
    run_id = "graph-node-id"
    await _create_run(session_factory, _routine(), run_id=run_id, repo=repo)

    mgr = FakeConnectionManager()
    batcher = OutputBatcher(session_factory=session_factory, connection_manager=mgr)

    async def on_agent_output(context: GraphDispatchContext, lines: list[str]) -> None:
        task_id = str(
            context.node_payload.get("task_id")
            or context.node_payload.get("task_region_id")
            or context.node_id
        )
        attempt_num = int(context.node_payload.get("attempt_number") or 1)
        for line in lines:
            await batcher.add_line(
                context.run_id, task_id, attempt_num, line, node_id=context.node_id
            )

    driver = _driver(
        session_factory,
        repo=repo,
        agents={
            "worker": OutputAgent(["output"]),
            "verifier": OutputAgent(["verify output"], grade="A"),
        },
        on_agent_output=on_agent_output,
    )

    await driver.run(run_id)
    await batcher.flush_immediate()

    # Every broadcast event must carry a non-None node_id for frontend attribution
    assert all(e.node_id is not None for e in mgr.events), (
        "Each broadcast agent_output event must carry node_id for graph node attribution"
    )
    # The persisted activity events must also carry node_id
    events = await _activity_events(session_factory, run_id)
    assert all(event["payload"].get("node_id") is not None for event in events), (
        "Persisted agent_output events must include node_id for graph node attribution"
    )


@pytest.mark.graph_qualification
async def test_completed_graph_retains_node_detail_attempts_and_canonical_grades(
    file_db: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    tmp_path: Path,
) -> None:
    """Canonical lifecycle completion does not invalidate unrelated archived worker/verifier owners."""
    _, factory = file_db
    repo = tmp_path / "repo-completed-detail"
    _init_repo(repo)
    run_id = "completed-node-detail"
    await _create_run(factory, _routine(), run_id=run_id, repo=repo)
    contexts: list[GraphDispatchContext] = []
    driver = _driver(
        factory,
        repo=repo,
        agents={"worker": OutputAgent([]), "verifier": OutputAgent([], grade="A")},
        on_agent_output=None,
        dispatch_contexts=contexts,
    )
    outcome = await driver.run(run_id)
    assert outcome.completed
    async with factory() as session:
        store = GraphEventStore(session)
        events = await store.read_run(run_id)
        assert any(
            event.event_type == "output_record_accepted"
            and event.payload.get("producer_node_id") == "run_lifecycle"
            and event.payload.get("schema") == "CompletionDecision"
            for event in events
        )
        await store.rebuild_archival_views(run_id)
        await store.ensure_read_models(run_id)
        await session.commit()
    app = create_app(
        db_path=str(tmp_path / "graph-activity.db"),
        spawn_agents=False,
        artifact_project_root=tmp_path / "isolated-artifacts",
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for context in contexts:
            if context.node_kind not in {"worker", "verifier"}:
                continue
            response = await client.get(
                f"/api/runs/{run_id}/graph/nodes/{context.node_id}?payload_mode=full"
            )
            assert response.status_code == 200, response.text
            assert response.json()["state"] == "completed"
        pseudo_node = await client.get(
            f"/api/runs/{run_id}/graph/nodes/run_lifecycle?payload_mode=full"
        )
        assert pseudo_node.status_code == 404
        response = await client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        task = response.json()["steps"][0]["tasks"][0]
        assert task["graph_progress_available"]
        assert task["current_attempt"] == 1
        assert task["attempts_summary"] == [{"attempt_num": 1, "outcome": "passed"}]
        assert task["grade_summary"][0]["grade"] == "A"
