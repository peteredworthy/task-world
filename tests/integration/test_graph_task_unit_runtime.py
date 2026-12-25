"""Task units through the production dispatcher, Git worktree and durable store.

The rules of the revision loop are pure and proven in
tests/unit/test_graph_task_units.py. These tests prove what only the runtime
can: what a builder finds in its worktree after a failed review, a hand-back,
a crash or a stall, and which snapshot each of its executions starts from.
"""

from __future__ import annotations

import shutil
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from orchestrator.api import create_app
from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import AgentRunnerType, RoutineConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    EventEnvelope,
    GraphRunOutcome,
    TaskUnitValue,
    node_states_view,
    project_graph_outcome,
    project_graph_projection_snapshot,
    project_task_states,
    task_region_id,
    task_units_view,
)
from orchestrator.graph_runtime import (
    GraphCommandResult,
    GraphController,
    GraphDispatchContext,
    GraphDispatchExecutor,
    OutboxDispatcher,
    OutboxItem,
    assemble_graph_dispatch_context,
    read_graph_lifecycle_view,
    seed_run,
)
from orchestrator.graph_runtime.prompts import prepare_runner_prompt
from orchestrator.runners import AgentRunner, seed_default_agents
from orchestrator.runners.types import (
    AgentMetadataCallback,
    ChecklistUpdateCallback,
    EscalationCallback,
    ExecutionContext,
    ExecutionResult,
    GradeCallback,
    LogLineCallback,
    SubmitCallback,
)
from orchestrator.state import create_run_from_routine
from orchestrator.workflow import GraphRunDriver, SignalConsumer, WorkflowService
from tests.integration.git_helpers import _git
from tests.integration.test_graph_activity_stream import ClarificationAgent
from tests.integration.test_graph_runner_e2e import (
    AgentFactory,
    FixedClock,
    PlannerSubmitAgent,
    ScriptedUnitWorkerAgent,
    SequencedGradingAgent,
    SequentialIds,
    SubmitAgent,
    _create_repo,
    _read_events,
    _schedule_dispatch_and_wait,
)
from tests.unit.graph_task_unit_harness import Verdict, member_delivery_payload

pytestmark = [pytest.mark.graph_qualification, pytest.mark.xdist_group("task_unit_runtime")]

RUN_ID = "task-unit-runtime"
BUILDER = "worker-step-1-task-1"
VERIFIER = "verifier-step-1-task-1"


class WritingAgent(SubmitAgent):
    """Writes the given files, then submits."""

    def __init__(self, files: dict[str, str]) -> None:
        super().__init__()
        self._files = files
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
        for relative, text in self._files.items():
            path = Path(context.working_dir, relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return await super().execute(context, on_checklist_update, on_submit)


def _ordinary_change() -> dict[str, str]:
    """About 8 KB of text in five files, the size of tier B's failed submissions."""
    code_line = 'def part_{0}(text: str) -> str:\n    return text.replace("\\t", " ")  # é\n'
    test_line = 'def test_part_{0}() -> None:\n    assert part_{0}("a\\tb") == "a b"\n\n'
    prose = 'The duration parser accepts “1h30m” and ISO 8601 "PT1H30M" forms.\n'
    return {
        "tidbits/durations.py": "".join(code_line.format(i) for i in range(36)),
        "tests/test_durations.py": "".join(test_line.format(i) for i in range(24)),
        "docs/durations/intent.md": prose * 30,
        "docs/durations/success-criteria.md": prose * 26,
        "docs/durations/plan.md": prose * 4,
    }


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


class RecordingPlannerAgent(PlannerSubmitAgent):
    """A planner that records which nodes reached it."""

    def __init__(self) -> None:
        super().__init__()
        self.node_ids: list[str] = []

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
        self.node_ids.append(context.node_id)
        return await super().execute(context, on_checklist_update, on_submit)


class RecordIdGradingAgent(SequencedGradingAgent):
    """Grades requirement `req-1` by its record id, as a live verifier did."""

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
        async def grade_by_record(requirement_id: str, grade: str, reason: str | None) -> None:
            assert on_grade is not None
            record_id = f"requirement-step-1-task-1-{requirement_id}"
            await on_grade(record_id, "C", "first look")
            await on_grade(f"requirement_{record_id}", grade, reason)

        return await super().execute(
            context, on_checklist_update, on_submit, on_output, grade_by_record
        )


def _routine(**task: object) -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "task-unit-runtime",
            "name": "Task unit runtime",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Parse durations",
                            "task_context": "Write the duration parser.",
                            "retry": {"max_attempts": 3},
                            "requirements": [{"id": "req-1", "desc": "Requirement passes."}],
                            "verifier": {"rubric": [{"id": "req-1", "text": "Does it pass?"}]},
                            **task,
                        }
                    ],
                }
            ],
        }
    )


class UnitRuntime:
    """The task-unit run in `root`: its database, worktree and artifacts."""

    def __init__(self, root: Path, *, first_id: int = 1) -> None:
        self.repo = root / "repo"
        self.engine = create_engine(root / "run.db")
        self.sessions = create_session_factory(self.engine)
        self.clock = FixedClock()
        self.ids = SequentialIds(first_id)
        self.controller = GraphController(self.sessions, self.clock, self.ids, auto_dispatch=False)
        self._artifacts = FilesystemArtifactStore(root / "artifacts")

    async def start(
        self,
        routine: RoutineConfig,
        *,
        authored: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        task_units: bool = True,
    ) -> None:
        """Create, seed and start the run. `authored` replaces its stored routine."""
        await init_db(self.engine)
        _create_repo(self.repo)
        run = create_run_from_routine(
            routine, repo_name="repo", source_branch="main", config=config or {}
        )
        run.id = RUN_ID
        run.routine_embedded = authored or routine.model_dump(mode="json", by_alias=True)
        run.worktree_path = str(self.repo)
        run.agent_runner_type = AgentRunnerType.CODEX_SERVER
        async with self.sessions() as session:
            await WorkflowService(session).create_run(run)
        await seed_run(
            self.sessions,
            routine,
            run_id=RUN_ID,
            clock=self.clock,
            id_gen=self.ids,
            run_config=config,
            task_units=task_units,
        )
        await self.command("accept_run")
        await self.command("start")

    def executor(self, agents: dict[str, AgentRunner]) -> GraphDispatchExecutor:
        return GraphDispatchExecutor(
            self.sessions,
            self.controller,
            AgentFactory(agents),
            worktree_path=self.repo,
            artifact_store=self._artifacts,
        )

    async def dispatch(self, agents: dict[str, AgentRunner], *, ticks: int) -> None:
        executor = self.executor(agents)
        dispatcher = OutboxDispatcher(self.sessions, executor, self.clock)
        for _ in range(ticks):
            await _schedule_dispatch_and_wait(self.controller, dispatcher, executor, RUN_ID)

    async def drive_to_the_end(self, agents: dict[str, AgentRunner]) -> GraphRunOutcome:
        """Hand the run to the production driver, which also commits the result."""

        def runtime_builder(*_: Any, **__: Any) -> tuple[GraphController, GraphDispatchExecutor]:
            return self.controller, self.executor(agents)

        return await GraphRunDriver(
            self.sessions,
            _create_service,
            clock=self.clock,
            id_gen=self.ids,
            runtime_builder=runtime_builder,
        ).run(RUN_ID)

    async def apply_signals(self) -> None:
        """Consume the run's queued signals once, as the server's consumer does."""

        async def idle_graph_runner(_run_id: str) -> None:
            return

        await SignalConsumer(
            self.sessions, _create_service, graph_runner=idle_graph_runner
        )._process_run(RUN_ID)

    async def context(self, item: OutboxItem) -> GraphDispatchContext:
        """Assemble what a runner for `item` would be given, without starting one."""
        return await assemble_graph_dispatch_context(
            self.sessions, item, worktree_path=str(self.repo)
        )

    async def command(
        self, name: str, payload: dict[str, object] | None = None
    ) -> GraphCommandResult:
        return await self.controller.handle_command(
            RUN_ID, await self.controller.current_position(RUN_ID), name, payload
        )

    async def lease(self) -> OutboxItem:
        """Lease the next ready node and return its dispatch."""
        scheduled = await self.command("schedule_tick", {"max_grants": 1, "lease_seconds": 600})
        (item,) = [item for item in scheduled.outbox_items if item.kind == "agent_dispatch"]
        return item

    async def deliver(self, item: OutboxItem, verdict: Verdict = "pass") -> None:
        """Accept a leased member's records as its runner would have delivered them."""
        lease = item.payload
        await self.command(
            "acknowledge_start",
            {
                "node_id": lease["node_id"],
                "lease_id": lease["lease_id"],
                "lease_generation": lease["generation"],
                "execution_id": lease["execution_id"],
            },
        )
        position = await self.controller.current_position(RUN_ID)
        delivered = await self.command(
            "submit_callback",
            member_delivery_payload(
                await self.controller.read_projection(RUN_ID),
                str(lease["node_id"]),
                dict(lease),
                verdict=verdict,
                sequence=position,
                observed_graph_position=position,
            ),
        )
        assert delivered.events[0].event_type == "callback_accepted", delivered.events[0]

    async def events(self) -> list[EventEnvelope]:
        return await _read_events(self.sessions, RUN_ID)

    async def unit(self) -> TaskUnitValue:
        projection = await self.controller.read_projection(RUN_ID)
        return task_units_view(projection)[task_region_id("step-1", "task-1")].unit


async def _create_service(session: AsyncSession) -> WorkflowService:
    return WorkflowService(session)


@dataclass(frozen=True)
class FailedReview:
    """A real run, saved just after its first candidate failed review."""

    live: Path
    saved: Path
    builder_prompt: str
    verifier_prompt: str


@pytest.fixture(scope="module")
async def failed_review(tmp_path_factory: pytest.TempPathFactory) -> FailedReview:
    root = tmp_path_factory.mktemp("task-unit-runtime")
    live = root / "live"
    live.mkdir()
    runtime = UnitRuntime(live)
    try:
        await runtime.start(_routine())
        builder = WritingAgent({f"{BUILDER}-attempt-1.txt": "attempt 1\n", **_ordinary_change()})
        verifier = SequencedGradingAgent(["C"])
        await runtime.dispatch({"worker": builder, "verifier": verifier}, ticks=2)
    finally:
        await runtime.engine.dispose()
    shutil.copytree(live, root / "saved")
    return FailedReview(live, root / "saved", builder.prompts[0], verifier.prompts[0])


@pytest.fixture
async def reviewed(failed_review: FailedReview) -> AsyncGenerator[UnitRuntime, None]:
    """This test's own copy of the run, in revision 2 with candidate 1 in its worktree.

    The copy goes back to the original path, which the run's rows name.
    """
    shutil.rmtree(failed_review.live)
    shutil.copytree(failed_review.saved, failed_review.live)
    runtime = UnitRuntime(failed_review.live, first_id=10_000)
    yield runtime
    await runtime.engine.dispose()


def _payloads(
    events: list[EventEnvelope], event_type: str, **facts: object
) -> list[dict[str, Any]]:
    return [
        event.payload
        for event in events
        if event.event_type == event_type
        and all(event.payload.get(key) == value for key, value in facts.items())
    ]


async def test_a_unit_run_survives_a_failed_review_and_a_hand_back(
    failed_review: FailedReview, reviewed: UnitRuntime
) -> None:
    """The f6a543f9 shape completes after a failed review and a builder hand-back.

    Only the failed review spends a revision. The builder continues on its
    saved work and the verifier sees a single submitted candidate per revision.
    """
    builder = ScriptedUnitWorkerAgent({BUILDER: ["exit", "submit"]}, first_attempt=2)
    verifier = RecordIdGradingAgent(["A"])

    outcome = await reviewed.drive_to_the_end({"worker": builder, "verifier": verifier})

    assert outcome.completed, outcome
    unit = await reviewed.unit()
    assert (unit.status, unit.revision, unit.accepted_candidate_id) == (
        "closed",
        2,
        "candidate-step-1-task-1-2",
    )
    first, second, third = (f"{BUILDER}-attempt-{attempt}.txt" for attempt in (1, 2, 3))
    assert builder.files_at_start[BUILDER] == [[first], [first, second]]
    events = await reviewed.events()
    assert [
        record["candidate_id"]
        for record in _payloads(events, "output_record_accepted", producer_node_id=BUILDER)
        if record.get("record_type") == "candidate"
    ] == ["candidate-step-1-task-1-1", "candidate-step-1-task-1-2"]

    # Each execution starts from the builder's own last work, not a rollback.
    (checkpoint,) = _payloads(events, "task_builder_checkpointed")
    assert (checkpoint["revision"], checkpoint["changed_path_count"]) == (2, 1)
    candidate_one, _ = _payloads(events, "file_state_accepted", producer_node_id=BUILDER)
    bases = [
        lease["base_snapshot_id"] for lease in _payloads(events, "lease_granted", node_id=BUILDER)
    ]
    assert bases[1:] == [candidate_one["snapshot_id"], checkpoint["snapshot_id"]]
    assert not _payloads(events, "runner_recovery_requested")
    assert not _payloads(events, "node_created", kind="planner")

    # Each role is told what happened, in the revision where it applies.
    assert "then call submit before ending" in failed_review.builder_prompt
    assert "revision:" not in failed_review.builder_prompt
    assert "Revision 2 of 3" not in failed_review.verifier_prompt
    after_review, after_hand_back = builder.prompts[BUILDER]
    assert "revision: attempt 2 of 3." in after_review
    assert "ended without submitting" in after_hand_back
    assert "half done, out of turns." in after_hand_back
    (verifier_prompt,) = verifier.prompts
    assert "Revision 2 of 3: the previous candidate" in verifier_prompt

    # Tier B (2026-12-02): grades that name the requirement's record are that
    # requirement's grades, and the later of two stands.
    report = _payloads(events, "output_record_accepted", record_type="verification_report")[-1]
    assert [(grade["requirement_id"], grade["grade"]) for grade in report["value"]["grades"]] == [
        ("req-1", "A")
    ]

    committed = _git(["ls-tree", "-r", "--name-only", "HEAD"], reviewed.repo).splitlines()
    assert {first, second, third, "tidbits/durations.py"} <= set(committed)
    assert not _git(["status", "--porcelain"], reviewed.repo)


async def test_an_ordinary_few_file_change_fits_the_event_envelope(reviewed: UnitRuntime) -> None:
    """Tier B (2026-12-02): an 8 KB, five-file change outgrew the event envelope.

    The store copied each file-state record's body, candidate inspection
    included, into its nested `payload`, so a 17 KB inspection made a 36 KB
    event and every real implementation step crashed on submit.
    """
    (file_state,) = _payloads(
        await reviewed.events(), "file_state_accepted", producer_node_id=BUILDER
    )
    inspection = next(
        value
        for key, value in file_state["git"]["diff_summary"].items()
        if not key.endswith("_sha256")
    )
    assert len([entry for entry in inspection["entries"] if entry["content_complete"]]) >= 4
    assert file_state["payload"]["file_state_value_owner"] == "event.payload"
    assert "git" not in file_state["payload"]


async def test_a_change_of_many_files_is_finalized(reviewed: UnitRuntime) -> None:
    """A change past the old ~150-path ceiling stages and finalizes.

    Run f6a543f9's builder changed 311 files. Inline manifests and file-state
    inventories exceeded the 32 KiB event envelope, so the builder could not
    finalize and was left running.
    """
    change = {f"generated/file-{index:04d}.txt": f"{index}\n" for index in range(160)}
    await reviewed.dispatch({"worker": WritingAgent(change)}, ticks=1)

    projection = await reviewed.controller.read_projection(RUN_ID)
    assert node_states_view(projection)[BUILDER] == "submitted"
    events = await reviewed.events()
    assert _payloads(events, "runner_boundary_manifest_recorded")
    assert _payloads(events, "file_state_paths_recorded")
    assert not _payloads(events, "runner_recovery_requested")
    assert max(len(event.model_dump_json().encode()) for event in events) <= 32 * 1024


async def test_a_crash_in_a_revision_keeps_the_previous_candidate(reviewed: UnitRuntime) -> None:
    """A crash in revision 2 recovers to that execution's start, which holds candidate 1.

    The retry continues the revision (same candidate id, same findings) and sees
    the crash as this revision's prior failure.
    """
    builder = ScriptedUnitWorkerAgent({BUILDER: ["crash", "submit"]}, first_attempt=2)

    # The builder crashes, its worktree is restored, and the builder retries.
    await reviewed.dispatch({"worker": builder}, ticks=3)

    first = f"{BUILDER}-attempt-1.txt"
    assert builder.files_at_start[BUILDER] == [[first], [first]]
    crashed, retried = builder.prompts[BUILDER]
    assert "prior_attempt_failure" not in crashed
    assert f"{BUILDER} attempt 2 crashed" in retried
    assert "revision: attempt 2 of 3." in retried
    unit = await reviewed.unit()
    assert (unit.status, unit.revision) == ("open", 2)
    candidates = _payloads(
        await reviewed.events(), "output_record_accepted", producer_node_id=BUILDER
    )
    assert candidates[-1]["candidate_id"] == "candidate-step-1-task-1-2"


async def test_a_stalled_builder_holds_the_run_until_the_operator_resumes_it(
    reviewed: UnitRuntime,
) -> None:
    """A builder that returns without a change or a submission pauses the run.

    The API says so without asking for an answer, and resuming continues the
    same review revision on the same worktree.
    """
    builder = ScriptedUnitWorkerAgent({BUILDER: ["stall", "submit"]}, first_attempt=2)

    await reviewed.dispatch({"worker": builder}, ticks=2)

    projection = await reviewed.controller.read_projection(RUN_ID)
    assert builder.attempts == {BUILDER: 2}
    assert node_states_view(projection)[BUILDER] == "suspended"
    assert project_graph_outcome(
        RUN_ID, project_graph_projection_snapshot([], projection=projection)
    ).blocked_reason == (
        f"task_builder_paused: {BUILDER} "
        "(Builder ended without submitting. Work was saved in a checkpoint.)"
    )
    for name in ("pause", "pause"):
        await reviewed.command(name)
    app = create_app(db_path=str(reviewed.engine.url.database))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get(f"/api/runs/{RUN_ID}")
            assert response.status_code == 200, response.text
            body = response.json()
            (task,) = body["steps"][0]["tasks"]
            assert body["status"] == "paused"
            assert "resume" in body["available_actions"]
            assert (task["status"], task["pending_action_type"]) == ("paused", None)
            pending = await client.get(f"/api/runs/{RUN_ID}/pending-actions")
            assert pending.status_code == 200 and pending.json() == []
    finally:
        await app.state.engine.dispose()

    for name in ("resume", "resume"):
        await reviewed.command(name)
    await reviewed.dispatch({"worker": builder}, ticks=1)

    assert builder.files_at_start[BUILDER] == [[f"{BUILDER}-attempt-1.txt"]] * 2
    resumed = builder.prompts[BUILDER][1]
    assert "pick up the next unfinished action" in resumed
    assert "attempt 2: half done, out of turns." in resumed
    unit = await reviewed.unit()
    assert (unit.status, unit.revision) == ("open", 2)
    assert [
        (saved.revision, saved.changed_path_count, saved.paused)
        for saved in unit.builder_checkpoints
    ] == [(2, 0, True)]
    candidates = _payloads(
        await reviewed.events(), "output_record_accepted", producer_node_id=BUILDER
    )
    assert candidates[-1]["candidate_id"] == "candidate-step-1-task-1-2"


async def test_every_task_phase_is_briefed_with_the_authored_context(tmp_path: Path) -> None:
    """The builder, verifier and escalation planner all read the task's context file.

    This run's compiled graph lost the source's name; only the routine stored
    with the run still has it. The planner decides the unit's next step, so its
    brief must not open with the Builder's instructions to implement it.
    """
    intent = "Preserve the accepted requirement during recovery."
    source = {"artifact": "docs/{{feature}}/scope.md", "section": "Intent"}
    compiled_without_alias = _routine(
        task_context="INTENT:\n{{context.saved_intent}}",
        context_from=[source],
        retry={"max_attempts": 1},
    )
    authored = compiled_without_alias.model_dump(mode="json", by_alias=True)
    authored["steps"][0]["tasks"][0]["context_from"] = [{**source, "as_name": "saved_intent"}]
    planner = f"escalate-{BUILDER}"
    runtime = UnitRuntime(tmp_path)
    try:
        await runtime.start(
            compiled_without_alias, authored=authored, config={"feature": "changes"}
        )
        scope = runtime.repo / "docs" / "changes" / "scope.md"
        scope.parent.mkdir(parents=True)
        scope.write_text(f"## Intent\n{intent}\n## Other\nOutside the requested section.\n")
        async with runtime.sessions() as session:
            await seed_default_agents(session)
            await session.commit()

        prompts: dict[str, str] = {}
        while planner not in prompts:
            item = await runtime.lease()
            node_id = str(item.payload["node_id"])
            context = await runtime.context(item)
            if context.node_kind != "check":
                prompts[node_id] = prepare_runner_prompt(context)[0]
            if node_id != planner:
                await runtime.deliver(item, "fail" if node_id == VERIFIER else "pass")
    finally:
        await runtime.engine.dispose()

    assert list(prompts) == [BUILDER, VERIFIER, planner]
    for prompt in prompts.values():
        assert f"INTENT:\n{intent}" in prompt
        assert "{{context." not in prompt
        assert "Outside the requested section." not in prompt
    assert prompts[BUILDER].startswith("You are a Builder agent.")
    assert prompts[planner].startswith("A task used all of its attempts")


async def test_a_missing_required_context_file_stops_dispatch(tmp_path: Path) -> None:
    """A referenced required source that is missing fails dispatch and names the path."""
    routine = _routine(
        task_context="INTENT:\n{{context.intent}}",
        context_from=[{"artifact": "docs/intent.md", "as": "intent"}],
    )
    builder = ScriptedUnitWorkerAgent({})
    runtime = UnitRuntime(tmp_path)
    try:
        await runtime.start(routine)
        await runtime.dispatch({"worker": builder}, ticks=1)
        events = await runtime.events()
    finally:
        await runtime.engine.dispose()

    assert not builder.attempts
    reasons = [
        str(event.payload.get("reason"))
        for event in events
        if event.payload.get("node_id") == BUILDER
    ]
    missing = "required context source 'intent' was not found in the worktree: docs/intent.md"
    assert any(missing in reason for reason in reasons), reasons


async def test_the_controllers_recovery_planner_reaches_its_runner(tmp_path: Path) -> None:
    """Run f6a543f9, defect 1: a run without units sends a failed review to a gap planner.

    It used to fail at dispatch with "decision target does not declare its
    canonical routine snapshot input", which paused the run on a failed node.
    """
    planner = RecordingPlannerAgent()
    runtime = UnitRuntime(tmp_path)
    try:
        await runtime.start(_routine(), task_units=False)
        await runtime.deliver(await runtime.lease())
        await runtime.deliver(await runtime.lease(), "fail")
        events = await runtime.events()
        assert project_task_states(events)[task_region_id("step-1", "task-1")] == "needs_revision"
        (created,) = _payloads(events, "node_created", recovery_reason="failed_verification")

        executor = runtime.executor({"planner": planner})
        await executor.dispatch(await runtime.lease())
        await executor.wait_for_all()

        projection = await runtime.controller.read_projection(RUN_ID)
        assert planner.node_ids == [created["node_id"]]
        assert node_states_view(projection)[created["node_id"]] == "completed"
    finally:
        await runtime.engine.dispose()


async def test_an_answered_question_reaches_every_later_attempt_and_the_review(
    tmp_path: Path,
) -> None:
    """A builder's question pauses the run until the operator answers it through the API.

    The answer resumes the same revision on the saved draft, and stays in the
    brief of a retry after a failed execution and of the verifier.
    """
    question, answer = "Which audience should see the task detail?", "Only workspace members"
    worker = RetryAfterClarificationAgent()
    runtime = UnitRuntime(tmp_path)
    try:
        await runtime.start(_routine())
        await runtime.drive_to_the_end({"worker": worker})
        # The driver leaves the durable pause to the signal consumer.
        async with runtime.sessions() as session:
            assert (await read_graph_lifecycle_view(session, RUN_ID)).status != "paused"
        await runtime.apply_signals()
        async with runtime.sessions() as session:
            paused = await read_graph_lifecycle_view(session, RUN_ID)
        assert (paused.status, paused.pause_reason) == ("paused", "awaiting_user_input")
        (checkpoint,) = _payloads(await runtime.events(), "task_builder_checkpointed")
        assert (checkpoint["reason"], checkpoint["revision"], checkpoint["changed_paths"]) == (
            "awaiting_user_input",
            1,
            ["clarification-draft.txt"],
        )

        app = create_app(db_path=str(runtime.engine.url.database))
        url = f"/api/runs/{RUN_ID}"
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                (action,) = (await client.get(f"{url}/pending-actions")).json()
                assert action["task_id"] == "task-1"
                request = action["clarification_request"]
                history = f"{url}/tasks/task-1/clarifications"
                (asked,) = (await client.get(history)).json()["items"]
                assert asked["response"] is None

                async def respond(text: str) -> Response:
                    reply = {"question_id": request["questions"][0]["id"], "free_text": text}
                    return await client.post(
                        f"{history}/{request['id']}/respond", json={"answers": [reply]}
                    )

                accepted = await respond(answer)
                assert accepted.status_code == 200, accepted.text
                assert accepted.json()["new_status"] == "building"
                assert (await respond("A different audience")).status_code == 409
                (answered,) = (await client.get(history)).json()["items"]
                assert answered["response"]["answers"][0]["free_text"] == answer
        finally:
            await app.state.engine.dispose()
        await runtime.apply_signals()

        await runtime.command("resume")

        # The resumed builder fails, its worktree is restored, and the task goes on.
        await runtime.dispatch({"worker": worker}, ticks=1)
        assert question in worker.prompts[1] and answer in worker.prompts[1]
        retry = await runtime.lease()
        retried = await runtime.context(retry)
        await runtime.deliver(retry)
        reviewed = await runtime.context(await runtime.lease())
        assert (retried.node_id, retried.node_payload["attempt_number"]) == (BUILDER, 2)
        assert reviewed.node_id == VERIFIER
        for context in (retried, reviewed):
            assert context.clarification_decisions == (
                {"question": question, "decision": answer, "rationale": ""},
            )
            prompt = prepare_runner_prompt(context)[0]
            assert "human_clarification_decisions" in prompt and answer in prompt
        assert (runtime.repo / "clarification-draft.txt").read_text() == "rough draft\n"
        assert (await runtime.unit()).revision == 1
        assert not _payloads(await runtime.events(), "agent_died")
    finally:
        await runtime.engine.dispose()
