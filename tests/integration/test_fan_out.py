"""Integration tests for fan-out task expansion, script execution,
child task state management, and reset operations.

Uses real SQLite in-memory DB and real files via tmp_path. No mocking.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from pathlib import Path
import re
import shlex
import shutil

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from orchestrator.api import get_attempt_logs, get_task as get_task_detail
from orchestrator.config.models import RequirementConfig, StepConfig, TaskConfig
from orchestrator.config.models import RoutineConfig
from orchestrator.db import Base, TaskModel
from orchestrator.db import SqliteEventStore
from orchestrator.db import create_session_factory
from orchestrator.db import RunRepository
from orchestrator.db.access.mutations import save_run
from orchestrator.runners.executor import AgentRunnerExecutor
from orchestrator.runners.types import ExecutionContext, ExecutionResult
from orchestrator.config import (
    load_routine_from_path,
    AgentRunnerType,
    RoutineSource,
    RunStatus,
    TaskStatus,
)
from orchestrator.state.factory import create_run_from_routine
from orchestrator.state.models import Run, TaskState
from orchestrator.workflow.service import WorkflowService
from orchestrator.workflow import (
    FanOutExpansionFacts,
    InvalidTransitionError,
    SupersededFanOutAttemptError,
    TaskAction,
    TaskDecisionContext,
    decide_fan_out_expansion,
    decide_task_transition,
    derive_output_path,
    resolve_template,
)

pytestmark = pytest.mark.slow


async def _minimal_service_factory(session: AsyncSession) -> WorkflowService:
    """Minimal WorkflowService factory for test executor subclasses."""
    return WorkflowService(session)


async def test_fan_out_aggregation_reloads_children_after_competing_reset(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """A cached failed child cannot fail its parent after a competing reset."""
    routine = _load_routine("fan-out-test")
    run = _make_fan_out_run(routine, str(tmp_path))
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    (output_dir / "step-01.md").write_text("file 1")

    async with session_factory() as first, session_factory() as competitor:
        competing_service = WorkflowService(competitor)
        await save_run(competitor, run)
        await competitor.commit()
        parent = run.steps[1].tasks[0]
        children = await competing_service.expand_fan_out_task(run.id, parent.id)
        await competing_service.start_fan_out_child_task(run.id, children[0].id)
        await competing_service.update_child_task_state(
            run.id,
            children[0].id,
            originating_attempt_id=(await competing_service.get_task(run.id, children[0].id))
            .attempts[-1]
            .id,
            updates={"outcome": "failed"},
            terminal=True,
        )

        stale_service = WorkflowService(first)
        cached = await stale_service.get_run(run.id)
        cached_child = next(
            task for step in cached.steps for task in step.tasks if task.parent_task_id == parent.id
        )
        assert cached_child.status == TaskStatus.FAILED
        await first.commit()

        await competing_service.reset_fan_out_children(run.id, parent.id)
        await stale_service.complete_fan_out_parent(
            run.id,
            parent.id,
            all_passed=False,
        )

        first.expire_all()
        current = await stale_service.get_run(run.id)
        current_parent = next(
            task for step in current.steps for task in step.tasks if task.id == parent.id
        )
        current_child = next(
            task
            for step in current.steps
            for task in step.tasks
            if task.parent_task_id == parent.id
        )
        assert current_child.status == TaskStatus.PENDING
        assert current_parent.status == TaskStatus.FAN_OUT_RUNNING
        assert current.status == RunStatus.ACTIVE
        assert current.steps[1].completed is False


FIXTURES = Path(__file__).parent.parent / "fixtures" / "routines"


@pytest.fixture
async def session_factory(
    tmp_path: Path,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    # Use a file-based SQLite DB (NullPool) so concurrent fan-out child sessions each
    # get their own connection. StaticPool's single-connection design causes intermittent
    # transaction conflicts when asyncio.gather runs children concurrently: the second
    # BEGIN fails because SQLite only allows one open transaction per connection.
    # The complete database/journal tree is owned by pytest and removed on teardown.
    db_path = tmp_path / f"test_{uuid.uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield create_session_factory(engine)
    await engine.dispose()
    db_path.unlink(missing_ok=True)
    Path(str(db_path) + "-wal").unlink(missing_ok=True)
    Path(str(db_path) + "-shm").unlink(missing_ok=True)
    shutil.rmtree(tmp_path / ".orchestrator", ignore_errors=True)


@pytest.fixture
async def session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    async with session_factory() as s:
        yield s


def _load_routine(name: str) -> RoutineConfig:
    """Load and validate a routine from the fixtures directory."""
    return load_routine_from_path(FIXTURES / f"{name}.yaml")


def _make_fan_out_run(
    routine: RoutineConfig,
    worktree_path: str,
    run_id: str = "run-fan-out",
) -> Run:
    """Create a run from the fan-out routine with routine_embedded set."""
    run = create_run_from_routine(
        routine,
        repo_name="proj-1",
        source_branch="main",
        routine_source=RoutineSource.LOCAL,
        id_generator=iter(
            [run_id, "step-1", "task-1", "step-2", "task-2", "step-3", "task-3"]
        ).__next__,
    )
    run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
    run.execution_mode = "legacy"
    run.status = RunStatus.ACTIVE
    run.worktree_path = worktree_path
    return run


def _make_script_run(
    routine: RoutineConfig,
    worktree_path: str,
    run_id: str = "run-script",
) -> Run:
    """Create a run from the script routine with routine_embedded set."""
    run = create_run_from_routine(
        routine,
        repo_name="proj-1",
        source_branch="main",
        routine_source=RoutineSource.LOCAL,
        id_generator=iter([run_id, "step-1", "task-1"]).__next__,
    )
    run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
    run.execution_mode = "legacy"
    run.status = RunStatus.ACTIVE
    run.worktree_path = worktree_path
    return run


class _FanOutIntegrationAgent:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def execute(
        self,
        context: ExecutionContext,
        on_checklist_update: object,  # noqa: ARG002
        on_submit: object,
        on_output: object = None,
        on_grade: object = None,
        on_agent_metadata: object = None,  # noqa: ARG002
        on_escalation: object = None,  # noqa: ARG002
    ) -> ExecutionResult:
        self.prompts.append(context.prompt)
        if "Output file:" in context.prompt:
            match = re.search(r"^Output file: (.+)$", context.prompt, re.MULTILINE)
            assert match is not None
            output_rel = match.group(1).strip()
            output_path = Path(context.working_dir) / output_rel
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(f"processed {output_rel}")
            if on_output is not None:
                await on_output([f"wrote {output_rel}"])
            return ExecutionResult(success=True, output_lines=[f"built {output_rel}"])

        if on_output is not None:
            await on_output(["verifying fan-out parent"])
        if on_grade is not None:
            await on_grade("R1", "A", "All persisted child tasks completed successfully")
        await on_submit()
        return ExecutionResult(success=True, output_lines=["verified parent"])


class _FanOutExecutor(AgentRunnerExecutor):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(
            session_factory=session_factory,
            service_factory=_minimal_service_factory,
            spawn_agents=False,
        )
        self._agent = _FanOutIntegrationAgent()

    def _create_agent(
        self,
        agent_runner_type: AgentRunnerType,  # noqa: ARG002
        agent_runner_config: dict[str, object],  # noqa: ARG002
        run_id: str | None = None,  # noqa: ARG002
        phase: str = "building",  # noqa: ARG002
    ) -> _FanOutIntegrationAgent:
        return self._agent


class _SupersedingFanOutAgent(_FanOutIntegrationAgent):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__()
        self._session_factory = session_factory
        self.calls = 0
        self.replacement_attempt_id: str | None = None

    async def execute(
        self, context: ExecutionContext, *args: object, **kwargs: object
    ) -> ExecutionResult:
        del args, kwargs
        self.calls += 1
        async with self._session_factory() as session:
            service = WorkflowService(session)
            child = await service.get_task(context.run_id, context.task_id)
            attempt_one_id = child.attempts[-1].id
            await service.update_child_task_state(
                context.run_id,
                context.task_id,
                originating_attempt_id=attempt_one_id,
                updates={"outcome": "failed"},
                terminal=True,
            )
            await service.retry_fan_out_child(context.run_id, context.task_id)
            replacement = await service.start_fan_out_child_task(context.run_id, context.task_id)
            self.replacement_attempt_id = replacement.attempts[-1].id
        return ExecutionResult(success=True, output_lines=["late success"])


class _SupersedingFanOutExecutor(_FanOutExecutor):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(session_factory)
        self._agent = _SupersedingFanOutAgent(session_factory)


# ---------------------------------------------------------------------------
# Fan-out expansion tests
# ---------------------------------------------------------------------------


class TestFanOutExpansion:
    @pytest.mark.asyncio
    async def test_expand_fan_out_creates_children(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        """Expanding a fan-out task should create child tasks for each matched file."""
        # Create files matching the glob pattern in the worktree
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("Content of step 01")
        (output_dir / "step-02.md").write_text("Content of step 02")
        (output_dir / "step-03.md").write_text("Content of step 03")

        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))

        service = WorkflowService(session)
        from orchestrator.db import RunRepository

        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        # Find the fan-out task (T-02 in step S-02)
        fan_out_task = run.steps[1].tasks[0]
        assert fan_out_task.config_id == "T-02"

        children = await service.expand_fan_out_task(run.id, fan_out_task.id)

        assert len(children) == 3
        # Verify child properties
        for i, child in enumerate(children):
            assert child.parent_task_id == fan_out_task.id
            assert child.fan_out_index == i
            assert child.status == TaskStatus.PENDING
            assert child.max_attempts == 2  # from fan_out config
            assert child.fan_out_input is not None
            assert child.fan_out_output is not None
            assert "result.md" in child.fan_out_output

        # Parent should now be FAN_OUT_RUNNING
        reloaded = await repo.get(run.id)
        parent = reloaded.steps[1].tasks[0]
        assert parent.status == TaskStatus.FAN_OUT_RUNNING
        delegated_work = reloaded.oversight_state["delegated_work"]
        assert set(delegated_work) == {child.id for child in children}
        assert {item["status"] for item in delegated_work.values()} == {"running"}
        assert {item["generation"] for item in delegated_work.values()} == {0}
        launch_decisions = [
            item
            for item in reloaded.oversight_state["delegation_decisions"]
            if item.get("kind") == "launch"
        ]
        assert {item["work_id"] for item in launch_decisions} == {child.id for child in children}
        assert {item["expected_generation"] for item in launch_decisions} == {0}

        # Children should be in the step's task list
        step_tasks = reloaded.steps[1].tasks
        assert len(step_tasks) == 4  # 1 parent + 3 children
        assert any(
            item.get("kind") == "wait" for item in reloaded.oversight_state["delegation_decisions"]
        )
        events = await SqliteEventStore(session).get_stream(run.id)
        oversight_events = [
            event for event in events if event.event_type == "parent_oversight_facts_updated"
        ]
        assert len(oversight_events) == 1
        event_payload = json.loads(oversight_events[0].payload)
        event_work = event_payload["patch"]["delegated_work"]
        assert set(event_work) == {child.id for child in children}

    @pytest.mark.asyncio
    async def test_duplicate_expand_fan_out_is_policy_visible_noop(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("Content of step 01")

        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        first = await service.expand_fan_out_task(run.id, fan_out_task.id)
        second = await service.expand_fan_out_task(run.id, fan_out_task.id)

        owner = decide_fan_out_expansion(
            FanOutExpansionFacts(
                execution_mode="legacy",
                run_status=RunStatus.ACTIVE,
                parent_status=TaskStatus.FAN_OUT_RUNNING,
                parent_is_root=True,
                step_matches=True,
                has_routine=True,
                has_fan_out_config=True,
                has_worktree=True,
                existing_child_ids=tuple(child.id for child in first),
            )
        )

        assert owner.accepted and owner.no_op
        assert owner.child_ids == tuple(child.id for child in second)
        assert [child.id for child in second] == [child.id for child in first]
        reloaded = await repo.get(run.id)
        children = [
            task
            for step in reloaded.steps
            for task in step.tasks
            if task.parent_task_id == fan_out_task.id
        ]
        assert len(children) == 1
        assert reloaded.oversight_state["delegation_decisions"][-1]["kind"] == "wait"
        assert reloaded.oversight_state["delegation_decisions"][-1]["stable_state"] == (
            "WaitingOnDelegate"
        )

    @pytest.mark.asyncio
    async def test_expand_fan_out_uses_owner_for_invalid_run_admission(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        run.status = RunStatus.PAUSED
        await save_run(session, run)
        await session.commit()
        parent = run.steps[1].tasks[0]
        owner = decide_fan_out_expansion(
            FanOutExpansionFacts(
                execution_mode=run.execution_mode,
                run_status=run.status,
                parent_status=parent.status,
                parent_is_root=True,
                step_matches=True,
                has_routine=True,
                has_fan_out_config=True,
                has_worktree=True,
            )
        )

        with pytest.raises(InvalidTransitionError, match=owner.reason or ""):
            await WorkflowService(session).expand_fan_out_task(run.id, parent.id)

        assert not owner.accepted
        assert owner.reason == "fan-out expansion requires active run"

    @pytest.mark.asyncio
    async def test_accepted_empty_expansion_stays_empty_when_input_appears_later(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        await save_run(session, run)
        await session.commit()
        parent = run.steps[1].tasks[0]
        service = WorkflowService(session)

        first = await service.expand_fan_out_task(run.id, parent.id)
        (output_dir / "step-01.md").write_text("late input")
        second = await service.expand_fan_out_task(run.id, parent.id)
        events = await SqliteEventStore(session).get_stream(run.id)
        expansion_events = [
            event for event in events if event.event_type == "fan_out_children_created"
        ]

        assert first == []
        assert second == []
        assert len(expansion_events) == 1
        assert json.loads(expansion_events[0].payload)["children"] == []
        reloaded = await RunRepository(session).get(run.id)
        assert not [
            task
            for step in reloaded.steps
            for task in step.tasks
            if task.parent_task_id == parent.id
        ]

    @pytest.mark.asyncio
    async def test_expand_fan_out_resolves_template_variables_in_glob(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        """input_glob with {{variable}} placeholders must resolve before globbing."""
        feature_dir = tmp_path / "docs" / "my-feature"
        feature_dir.mkdir(parents=True)
        (feature_dir / "step-01-plan.md").write_text("Step 1 plan")
        (feature_dir / "step-02-plan.md").write_text("Step 2 plan")

        routine = RoutineConfig(
            id="fan-out-template-glob",
            name="Fan-out Template Glob",
            inputs=[{"name": "feature", "required": True}],  # type: ignore[list-item]
            steps=[
                StepConfig(
                    id="S-01",
                    title="Process",
                    tasks=[
                        TaskConfig(
                            id="T-01",
                            title="Process Step Plans",
                            fan_out={
                                "input_glob": "docs/{{feature}}/step-*-plan.md",
                                "output_pattern": "docs/{{feature}}/steps/{{item_stem}}.md",
                                "per_item_prompt": "Convert {{item_content}} to {{output_path}}",
                            },
                            requirements=[RequirementConfig(id="R1", desc="Step files created")],
                        )
                    ],
                )
            ],
        )
        run = create_run_from_routine(
            routine,
            repo_name="proj-1",
            source_branch="main",
            config={"feature": "my-feature"},
            routine_source=RoutineSource.LOCAL,
            id_generator=iter(["run-glob-tmpl", "step-1", "task-1"]).__next__,
        )
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.execution_mode = "legacy"
        run.status = RunStatus.ACTIVE
        run.worktree_path = str(tmp_path)

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[0].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)

        assert len(children) == 2, (
            f"Expected 2 children from docs/my-feature/step-*-plan.md, "
            f"got {len(children)} — {{{{feature}}}} likely not resolved in input_glob"
        )
        assert children[0].fan_out_input == "docs/my-feature/step-01-plan.md"
        assert children[1].fan_out_input == "docs/my-feature/step-02-plan.md"
        # Output paths should also have {{feature}} resolved
        assert "my-feature" in children[0].fan_out_output

    @pytest.mark.asyncio
    async def test_expand_fan_out_empty_glob(self, session: AsyncSession, tmp_path: Path) -> None:
        """Expanding a fan-out with no matching files returns an empty list."""
        # Create the output dir but no matching files
        (tmp_path / "output").mkdir()

        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))

        service = WorkflowService(session)
        from orchestrator.db import RunRepository

        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)

        assert children == []

        # Parent should still transition to FAN_OUT_RUNNING
        reloaded = await repo.get(run.id)
        parent = reloaded.steps[1].tasks[0]
        assert parent.status == TaskStatus.FAN_OUT_RUNNING


# ---------------------------------------------------------------------------
# Script task execution tests
# ---------------------------------------------------------------------------


class TestScriptExecution:
    @pytest.mark.asyncio
    async def test_recovered_attempt_rejects_old_script_process_success(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        """An old process cannot complete the replacement attempt made by recovery."""
        entered = tmp_path / "script-entered"
        release = tmp_path / "script-release"
        script = (
            f"touch {shlex.quote(str(entered))}; "
            f"while [ ! -f {shlex.quote(str(release))} ]; do sleep 0.02; done; exit 0"
        )
        routine = RoutineConfig(
            id="recover-running-script",
            name="Recover Running Script",
            steps=[
                {  # type: ignore[list-item]
                    "id": "S-01",
                    "title": "Script Step",
                    "tasks": [
                        {
                            "id": "T-01",
                            "title": "Script Task",
                            "script": script,
                            "requirements": [],
                        }
                    ],
                }
            ],
        )
        run = _make_script_run(routine, str(tmp_path), run_id="run-script-recovery-race")
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run.agent_runner_config = {"command": "test-agent"}

        async with session_factory() as setup:
            await save_run(setup, run)
            await setup.commit()

        async with session_factory() as executing_session:
            executing_service = WorkflowService(executing_session)
            execution = asyncio.create_task(
                executing_service.execute_script_task(run.id, run.steps[0].tasks[0].id)
            )
            for _ in range(250):
                if entered.exists():
                    break
                await asyncio.sleep(0.02)
            assert entered.exists(), "real script subprocess did not reach the barrier"

            async with session_factory() as competitor_session:
                competitor = WorkflowService(competitor_session)
                await competitor.apply_pause_run(run.id, reason="replace_running_script")
                await competitor.recover_run(
                    run.id,
                    run.steps[0].tasks[0].id,
                    reset_branch=False,
                )
                await competitor.apply_resume_run(run.id)

            release.touch()
            with pytest.raises(InvalidTransitionError, match="stale script execution"):
                await execution

        async with session_factory() as read_session:
            current = await RunRepository(read_session).get(run.id)
            task = current.steps[0].tasks[0]
            assert current.status == RunStatus.ACTIVE
            assert task.status == TaskStatus.BUILDING
            assert task.current_attempt == 2
            assert len(task.attempts) == 2
            assert task.attempts[-1].outcome is None
            assert task.attempts[-1].error is None

    @pytest.mark.asyncio
    async def test_script_task_success(self, session: AsyncSession, tmp_path: Path) -> None:
        """A script that exits 0 should mark the task COMPLETED."""
        routine = _load_routine("script-test")
        run = _make_script_run(routine, str(tmp_path))

        service = WorkflowService(session)
        from orchestrator.db import RunRepository

        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        task = run.steps[0].tasks[0]
        assert task.config_id == "T-01"

        result = await service.execute_script_task(run.id, task.id)

        assert result.success is True
        assert result.new_status == TaskStatus.COMPLETED

        # Verify the task state was persisted
        reloaded = await repo.get(run.id)
        task_state = reloaded.steps[0].tasks[0]
        assert task_state.status == TaskStatus.COMPLETED
        assert len(task_state.attempts) == 1
        assert task_state.attempts[0].outcome == "passed"
        assert task_state.attempts[0].agent_output is not None
        assert "hello world" in task_state.attempts[0].agent_output

    @pytest.mark.asyncio
    async def test_script_task_failure(self, session: AsyncSession, tmp_path: Path) -> None:
        """A script that exits non-zero should mark the task FAILED and pause the run."""
        # Create a routine with a failing script
        routine = RoutineConfig(
            id="fail-script",
            name="Fail Script",
            steps=[
                {  # type: ignore[list-item]
                    "id": "S-01",
                    "title": "Fail Step",
                    "tasks": [
                        {
                            "id": "T-01",
                            "title": "Fail Task",
                            "script": "exit 1",
                            "requirements": [],
                        }
                    ],
                }
            ],
        )
        run = _make_script_run(routine, str(tmp_path), run_id="run-fail")

        service = WorkflowService(session)
        from orchestrator.db import RunRepository

        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        task = run.steps[0].tasks[0]
        result = await service.execute_script_task(run.id, task.id)

        assert result.success is True
        assert result.new_status == TaskStatus.FAILED

        # Run should be paused
        reloaded = await repo.get(run.id)
        assert reloaded.status == RunStatus.PAUSED
        assert reloaded.pause_reason == "script_failed"

        # Task should be FAILED with error details
        task_state = reloaded.steps[0].tasks[0]
        assert task_state.status == TaskStatus.FAILED
        assert task_state.attempts[0].outcome == "failed"
        assert task_state.attempts[0].error is not None
        assert "exit" in task_state.attempts[0].error.lower()

    @pytest.mark.asyncio
    async def test_script_task_template_vars(self, session: AsyncSession, tmp_path: Path) -> None:
        """Script with {{variable}} placeholders should have them interpolated."""
        routine = RoutineConfig(
            id="template-script",
            name="Template Script",
            inputs=[{"name": "feature", "required": True}],  # type: ignore[list-item]
            steps=[
                {  # type: ignore[list-item]
                    "id": "S-01",
                    "title": "Template Step",
                    "tasks": [
                        {
                            "id": "T-01",
                            "title": "Template Task",
                            "script": "echo '{{feature}}'",
                            "requirements": [],
                        }
                    ],
                }
            ],
        )
        run = create_run_from_routine(
            routine,
            repo_name="proj-1",
            source_branch="main",
            config={"feature": "my-cool-feature"},
            routine_source=RoutineSource.LOCAL,
            id_generator=iter(["run-tmpl", "step-1", "task-1"]).__next__,
        )
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.execution_mode = "legacy"
        run.status = RunStatus.ACTIVE
        run.worktree_path = str(tmp_path)

        service = WorkflowService(session)
        from orchestrator.db import RunRepository

        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        task = run.steps[0].tasks[0]
        result = await service.execute_script_task(run.id, task.id)

        assert result.success is True
        assert result.new_status == TaskStatus.COMPLETED

        reloaded = await repo.get(run.id)
        task_state = reloaded.steps[0].tasks[0]
        # The script should have echoed the interpolated feature name
        assert "my-cool-feature" in task_state.attempts[0].agent_output


# ---------------------------------------------------------------------------
# Child task state updates and reset
# ---------------------------------------------------------------------------


class TestChildTaskStateManagement:
    @pytest.mark.asyncio
    async def test_stale_child_attempt_callbacks_cannot_mutate_retried_attempt(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path), run_id="stale-child-callback")
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        async with session_factory() as stale_session, session_factory() as competitor_session:
            competitor = WorkflowService(competitor_session)
            await save_run(competitor_session, run)
            await competitor_session.commit()
            parent = run.steps[1].tasks[0]
            child = (await competitor.expand_fan_out_task(run.id, parent.id))[0]
            started = await competitor.start_fan_out_child_task(run.id, child.id)
            attempt_one_id = started.attempts[-1].id

            stale = WorkflowService(stale_session)
            cached = await stale.get_task(run.id, child.id)
            assert cached.attempts[-1].id == attempt_one_id
            await stale_session.commit()

            await competitor.update_child_task_state(
                run.id,
                child.id,
                originating_attempt_id=attempt_one_id,
                updates={"outcome": "failed"},
                terminal=True,
            )
            await competitor.retry_fan_out_child(run.id, child.id)
            current = await competitor.start_fan_out_child_task(run.id, child.id)
            attempt_two_id = current.attempts[-1].id
            assert attempt_two_id != attempt_one_id

            for stale_outcome in ("passed", "failed"):
                with pytest.raises(SupersededFanOutAttemptError, match="was superseded"):
                    await stale.update_child_task_state(
                        run.id,
                        child.id,
                        originating_attempt_id=attempt_one_id,
                        updates={"outcome": stale_outcome},
                        terminal=True,
                    )
                await stale_session.rollback()

            competitor_session.expire_all()
            unchanged = await competitor.get_task(run.id, child.id)
            assert unchanged.status == TaskStatus.BUILDING
            assert unchanged.attempts[-1].id == attempt_two_id
            assert unchanged.attempts[-1].outcome is None

            await competitor.update_child_task_state(
                run.id,
                child.id,
                originating_attempt_id=attempt_two_id,
                updates={"outcome": "passed"},
                terminal=True,
            )
            completed = await competitor.get_task(run.id, child.id)
            assert completed.status == TaskStatus.COMPLETED
            assert completed.attempts[-1].id == attempt_two_id
            assert completed.attempts[-1].outcome == "passed"

    @pytest.mark.asyncio
    async def test_update_child_task_state(self, session: AsyncSession, tmp_path: Path) -> None:
        """update_child_task_state should apply outcome, status, and auto_verify_results."""
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))

        # Create matching files so expansion works
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        service = WorkflowService(session)
        from orchestrator.db import RunRepository

        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        assert len(children) == 1

        child = children[0]

        await service.start_fan_out_child_task(run.id, child.id)

        # Update child state
        now = datetime.now(timezone.utc)
        auto_verify = [{"id": "output_exists", "passed": True, "output": "ok"}]
        await service.update_child_task_state(
            run.id,
            child.id,
            originating_attempt_id=(await service.get_task(run.id, child.id)).attempts[-1].id,
            updates={
                "outcome": "passed",
                "auto_verify_results": auto_verify,
                "completed_at": now,
            },
            terminal=True,
        )

        # Verify updates were persisted
        reloaded = await repo.get(run.id)
        updated_child = None
        for step in reloaded.steps:
            for t in step.tasks:
                if t.id == child.id:
                    updated_child = t
                    break

        assert updated_child is not None
        assert updated_child.status == TaskStatus.COMPLETED
        assert len(updated_child.attempts) == 1
        assert updated_child.attempts[0].outcome == "passed"
        assert updated_child.attempts[0].auto_verify_results == auto_verify
        assert updated_child.attempts[0].completed_at == now
        events = await SqliteEventStore(session).get_stream(run.id)
        attempt_events = [event for event in events if event.event_type == "attempt_updated"]
        assert len(attempt_events) == 1
        event_payload = json.loads(attempt_events[0].payload)
        assert event_payload["task_id"] == child.id
        assert event_payload["auto_verify_results"] == auto_verify
        assert event_payload["new_task_status"] is None
        child_transitions = [
            json.loads(event.payload)
            for event in events
            if event.event_type == "task_status_changed"
            and json.loads(event.payload).get("task_id") == child.id
        ]
        assert child_transitions[-1]["new_status"] == "completed"
        child_results = [
            item
            for item in reloaded.oversight_state.get("delegation_results", [])
            if item.get("work_id") == child.id
        ]
        assert child_results == []

    @pytest.mark.asyncio
    async def test_parent_aggregation_records_fan_out_child_generation_one(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        child = children[0]

        owner_start = decide_task_transition(
            child,
            TaskAction.START_BUILDING,
            TaskDecisionContext(
                now=datetime(2025, 1, 1, tzinfo=timezone.utc),
                new_attempt_id="owner-start-attempt",
                duplicate_delivery=True,
                fan_out_child_admission=True,
                run_status=run.status,
                run_execution_mode=run.execution_mode,
            ),
        )
        await service.start_fan_out_child_task(run.id, child.id)
        reloaded = await repo.get(run.id)
        started_child = next(
            task for step in reloaded.steps for task in step.tasks if task.id == child.id
        )
        assert started_child.status == TaskStatus.BUILDING
        assert started_child.current_attempt == 1
        assert owner_start.accepted and not owner_start.no_op
        launch_decisions = [
            item
            for item in reloaded.oversight_state["delegation_decisions"]
            if item.get("work_id") == child.id and item.get("kind") == "launch"
        ]
        assert launch_decisions[-1]["expected_generation"] == 0
        assert reloaded.oversight_state["delegated_work"][child.id]["generation"] == 0

        await service.update_child_task_state(
            run.id,
            child.id,
            originating_attempt_id=(await service.get_task(run.id, child.id)).attempts[-1].id,
            updates={
                "outcome": "passed",
                "completed_at": datetime.now(timezone.utc),
            },
            terminal=True,
        )

        reloaded = await repo.get(run.id)
        child_results = [
            item
            for item in reloaded.oversight_state.get("delegation_results", [])
            if item.get("work_id") == child.id
        ]
        assert child_results == []

        await service.complete_fan_out_parent(
            run.id,
            fan_out_task.id,
            all_passed=True,
            to_verifying=True,
        )

        reloaded = await repo.get(run.id)
        child_results = [
            item
            for item in reloaded.oversight_state["delegation_results"]
            if item.get("work_id") == child.id
        ]
        assert child_results[-1]["generation"] == 1
        assert child_results[-1]["terminal_status"] == "completed"

    @pytest.mark.asyncio
    async def test_duplicate_start_fan_out_child_does_not_increment_attempts(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        child = children[0]

        await service.start_fan_out_child_task(run.id, child.id)
        owner_run = await repo.get(run.id)
        owner_child = next(
            task for step in owner_run.steps for task in step.tasks if task.id == child.id
        )
        owner_duplicate = decide_task_transition(
            owner_child,
            TaskAction.START_BUILDING,
            TaskDecisionContext(
                now=datetime(2025, 1, 1, tzinfo=timezone.utc),
                new_attempt_id="unused-duplicate-attempt",
                duplicate_delivery=True,
                fan_out_child_admission=True,
                run_status=owner_run.status,
                run_execution_mode=owner_run.execution_mode,
            ),
        )
        await service.start_fan_out_child_task(run.id, child.id)

        assert owner_duplicate.accepted and owner_duplicate.no_op

        reloaded = await repo.get(run.id)
        started_child = next(
            task for step in reloaded.steps for task in step.tasks if task.id == child.id
        )
        assert started_child.status == TaskStatus.BUILDING
        assert started_child.current_attempt == 1
        assert len(started_child.attempts) == 1
        assert all(
            item.get("reason") != "fan_out_child_already_building"
            for item in reloaded.oversight_state["delegation_decisions"]
        )

    @pytest.mark.asyncio
    async def test_fan_out_child_start_service_rejects_verifying_child(
        self,
        session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        status = TaskStatus.VERIFYING
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")
        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()
        parent = run.steps[1].tasks[0]
        child = (await service.expand_fan_out_task(run.id, parent.id))[0]
        await session.execute(
            update(TaskModel).where(TaskModel.id == child.id).values(status=status.value)
        )
        await session.commit()

        with pytest.raises(
            InvalidTransitionError,
            match="fan-out child start requires a pending child",
        ):
            await service.start_fan_out_child_task(run.id, child.id)

        persisted = await service.get_task(run.id, child.id)
        assert persisted.status == status
        assert persisted.attempts == []

    @pytest.mark.asyncio
    async def test_concurrent_child_completions_record_results_only_at_parent_aggregation(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path), run_id="run-concurrent-completions")
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")
        (output_dir / "step-02.md").write_text("file 2")

        async with session_factory() as session:
            service = WorkflowService(session)
            repo = RunRepository(session)
            await save_run(repo.session, run)
            await session.commit()

            fan_out_task = run.steps[1].tasks[0]
            children = await service.expand_fan_out_task(run.id, fan_out_task.id)
            for child in children:
                await service.start_fan_out_child_task(run.id, child.id)

        async def complete_child(child_id: str) -> None:
            async with session_factory() as child_session:
                child_service = WorkflowService(child_session)
                await child_service.update_child_task_state(
                    run.id,
                    child_id,
                    originating_attempt_id=(await child_service.get_task(run.id, child_id))
                    .attempts[-1]
                    .id,
                    updates={
                        "outcome": "passed",
                        "completed_at": datetime.now(timezone.utc),
                    },
                    terminal=True,
                )

        await asyncio.gather(*(complete_child(child.id) for child in children))

        async with session_factory() as session:
            service = WorkflowService(session)
            repo = RunRepository(session)
            reloaded = await repo.get(run.id)
            child_ids = {child.id for child in children}
            child_results_before_parent = [
                item
                for item in reloaded.oversight_state.get("delegation_results", [])
                if item.get("work_id") in child_ids
            ]
            assert child_results_before_parent == []

            await service.complete_fan_out_parent(
                run.id,
                fan_out_task.id,
                all_passed=True,
                to_verifying=True,
            )

            reloaded = await repo.get(run.id)
            child_results_after_parent = [
                item
                for item in reloaded.oversight_state["delegation_results"]
                if item.get("work_id") in child_ids
            ]
            assert {item["work_id"] for item in child_results_after_parent} == child_ids
            assert all(
                item["terminal_status"] == "completed" for item in child_results_after_parent
            )

    @pytest.mark.asyncio
    async def test_complete_fan_out_parent_records_awaiting_gate(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        await service.start_fan_out_child_task(run.id, children[0].id)
        await service.update_child_task_state(
            run.id,
            children[0].id,
            originating_attempt_id=(await service.get_task(run.id, children[0].id)).attempts[-1].id,
            updates={"outcome": "passed"},
            terminal=True,
        )
        await service.complete_fan_out_parent(
            run.id,
            fan_out_task.id,
            all_passed=True,
            to_verifying=True,
        )

        reloaded = await repo.get(run.id)
        parent_step = next(
            step for step in reloaded.steps if fan_out_task.id in {t.id for t in step.tasks}
        )
        parent = next(
            task for step in reloaded.steps for task in step.tasks if task.id == fan_out_task.id
        )
        assert parent.status == TaskStatus.VERIFYING
        assert parent_step.completed is False
        assert reloaded.oversight_state["delegation_decisions"][-1]["stable_state"] == (
            "AwaitingGate"
        )
        assert reloaded.oversight_state["delegation_results"][-1]["work_id"] == fan_out_task.id
        assert any(
            item.get("work_id") == children[0].id
            for item in reloaded.oversight_state["delegation_results"]
        )
        events = await SqliteEventStore(session).get_stream(run.id)
        emitted_types = [event.event_type for event in events]
        assert "task_status_changed" in emitted_types
        assert "fan_out_completed" in emitted_types
        assert "step_completed" not in emitted_types

    @pytest.mark.asyncio
    async def test_complete_fan_out_parent_terminal_completion_emits_step_completed(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        run.steps[0].completed = True
        run.current_step_index = 1
        run.steps[1].tasks[0].has_verification = False
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        await service.start_fan_out_child_task(run.id, children[0].id)
        await service.update_child_task_state(
            run.id,
            children[0].id,
            originating_attempt_id=(await service.get_task(run.id, children[0].id)).attempts[-1].id,
            updates={"outcome": "passed"},
            terminal=True,
        )
        await service.complete_fan_out_parent(
            run.id,
            fan_out_task.id,
            all_passed=True,
            to_verifying=False,
        )

        reloaded = await repo.get(run.id)
        parent_step = next(
            step for step in reloaded.steps if fan_out_task.id in {t.id for t in step.tasks}
        )
        parent = next(
            task for step in reloaded.steps for task in step.tasks if task.id == fan_out_task.id
        )
        assert parent.status == TaskStatus.COMPLETED
        assert parent_step.completed is True

        events = await SqliteEventStore(session).get_stream(run.id)
        emitted_types = [event.event_type for event in events]
        assert "task_status_changed" in emitted_types
        assert "fan_out_completed" in emitted_types
        assert "step_completed" in emitted_types

    @pytest.mark.asyncio
    async def test_terminal_fan_out_parent_does_not_complete_unfinished_sibling_step(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        run.steps[0].completed = True
        run.current_step_index = 1
        parent = run.steps[1].tasks[0]
        parent.has_verification = False
        run.steps[1].tasks.append(
            TaskState(
                id="unfinished-sibling",
                config_id="unfinished-sibling",
                title="Unfinished sibling",
                status=TaskStatus.PENDING,
            )
        )
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()
        children = await service.expand_fan_out_task(run.id, parent.id)
        await service.start_fan_out_child_task(run.id, children[0].id)
        await service.update_child_task_state(
            run.id,
            children[0].id,
            originating_attempt_id=(await service.get_task(run.id, children[0].id)).attempts[-1].id,
            updates={"outcome": "passed"},
            terminal=True,
        )

        await service.complete_fan_out_parent(
            run.id,
            parent.id,
            all_passed=True,
            to_verifying=False,
        )

        reloaded = await repo.get(run.id)
        assert reloaded.steps[1].completed is False
        events = await SqliteEventStore(session).get_stream(run.id)
        assert "step_completed" not in [event.event_type for event in events]

    @pytest.mark.asyncio
    async def test_complete_fan_out_parent_failure_pauses_with_reason(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        run.steps[0].completed = True
        run.current_step_index = 1
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        await service.start_fan_out_child_task(run.id, children[0].id)
        await service.update_child_task_state(
            run.id,
            children[0].id,
            originating_attempt_id=(await service.get_task(run.id, children[0].id)).attempts[-1].id,
            updates={"outcome": "failed"},
            terminal=True,
        )
        await service.complete_fan_out_parent(
            run.id,
            fan_out_task.id,
            all_passed=False,
            to_verifying=False,
        )

        reloaded = await repo.get(run.id)
        parent_step = next(
            step for step in reloaded.steps if fan_out_task.id in {t.id for t in step.tasks}
        )
        parent = next(
            task for step in reloaded.steps for task in step.tasks if task.id == fan_out_task.id
        )
        assert parent.status == TaskStatus.FAILED
        assert parent_step.completed is True
        assert reloaded.status == RunStatus.PAUSED
        assert reloaded.pause_reason == "fan_out_child_failed"

        events = await SqliteEventStore(session).get_stream(run.id)
        emitted_types = [event.event_type for event in events]
        assert "task_status_changed" in emitted_types
        assert "fan_out_completed" in emitted_types
        assert "step_completed" in emitted_types
        status_payloads = [
            json.loads(event.payload)
            for event in events
            if event.event_type == "run_status_changed"
        ]
        assert status_payloads[-1]["new_status"] == "paused"
        assert status_payloads[-1]["pause_reason"] == "fan_out_child_failed"

    @pytest.mark.asyncio
    async def test_complete_fan_out_parent_waits_if_any_child_pending(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")
        (output_dir / "step-02.md").write_text("file 2")

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        await service.start_fan_out_child_task(run.id, children[0].id)
        await service.update_child_task_state(
            run.id,
            children[0].id,
            originating_attempt_id=(await service.get_task(run.id, children[0].id)).attempts[-1].id,
            updates={"outcome": "passed"},
            terminal=True,
        )

        await service.complete_fan_out_parent(
            run.id,
            fan_out_task.id,
            all_passed=True,
            to_verifying=False,
        )

        reloaded = await repo.get(run.id)
        parent = next(
            task for step in reloaded.steps for task in step.tasks if task.id == fan_out_task.id
        )
        assert parent.status == TaskStatus.FAN_OUT_RUNNING
        assert reloaded.oversight_state["delegation_decisions"][-1]["kind"] == "wait"
        assert reloaded.oversight_state["delegation_decisions"][-1]["reason"] == (
            "fan_out_children_still_running"
        )

    @pytest.mark.asyncio
    async def test_reset_fan_out_children_preserves_completed(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        """reset_fan_out_children should only reset non-completed children; completed ones are preserved."""
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))

        # Create matching files
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")
        (output_dir / "step-02.md").write_text("file 2")

        service = WorkflowService(session)
        from orchestrator.db import RunRepository

        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        assert len(children) == 2

        # Mark first child as COMPLETED, second as FAILED, parent as FAILED
        reloaded = await repo.get(run.id)
        child_ids = []
        for step in reloaded.steps:
            for t in step.tasks:
                if t.parent_task_id == fan_out_task.id:
                    child_ids.append(t.id)
            for i, t in enumerate(step.tasks):
                if t.parent_task_id == fan_out_task.id:
                    t.status = TaskStatus.COMPLETED if t.id == child_ids[0] else TaskStatus.FAILED
                if t.id == fan_out_task.id:
                    t.status = TaskStatus.FAILED
        await save_run(repo.session, reloaded)
        await session.commit()

        # Reset children
        await service.reset_fan_out_children(run.id, fan_out_task.id)

        # Verify: parent is FAN_OUT_RUNNING, completed child preserved, failed child reset
        reloaded = await repo.get(run.id)
        parent = None
        child_status_map: dict[str, TaskStatus] = {}
        for step in reloaded.steps:
            for t in step.tasks:
                if t.id == fan_out_task.id:
                    parent = t
                if t.parent_task_id == fan_out_task.id:
                    child_status_map[t.id] = t.status

        assert parent is not None
        assert parent.status == TaskStatus.FAN_OUT_RUNNING
        assert len(child_status_map) == 2
        # First child was COMPLETED — should be preserved
        assert child_status_map[child_ids[0]] == TaskStatus.COMPLETED
        # Second child was FAILED — should be reset to PENDING
        assert child_status_map[child_ids[1]] == TaskStatus.PENDING
        retry_decisions = [
            item
            for item in reloaded.oversight_state["delegation_decisions"]
            if item.get("work_id") == child_ids[1] and item.get("kind") == "retry"
        ]
        assert retry_decisions[-1]["expected_generation"] == 0

    @pytest.mark.asyncio
    async def test_retry_fan_out_child_records_retry_generation(
        self, session: AsyncSession, tmp_path: Path
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path))
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")

        service = WorkflowService(session)
        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        fan_out_task = run.steps[1].tasks[0]
        children = await service.expand_fan_out_task(run.id, fan_out_task.id)
        child = children[0]
        await service.start_fan_out_child_task(run.id, child.id)
        await service.update_child_task_state(
            run.id,
            child.id,
            originating_attempt_id=(await service.get_task(run.id, child.id)).attempts[-1].id,
            updates={
                "outcome": "failed",
                "completed_at": datetime.now(timezone.utc),
            },
            terminal=True,
        )

        await service.retry_fan_out_child(run.id, child.id)

        reloaded = await repo.get(run.id)
        retried_child = next(
            task for step in reloaded.steps for task in step.tasks if task.id == child.id
        )
        assert retried_child.status == TaskStatus.PENDING
        retry_decisions = [
            item
            for item in reloaded.oversight_state["delegation_decisions"]
            if item.get("work_id") == child.id and item.get("kind") == "retry"
        ]
        assert retry_decisions[-1]["expected_generation"] == 1
        assert reloaded.oversight_state["delegated_work"][child.id]["generation"] == 2


class TestFanOutRegression:
    @pytest.mark.asyncio
    async def test_superseded_executor_callback_stops_without_retrying_replacement(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path), run_id="superseded-executor")
        run.steps[0].completed = True
        run.current_step_index = 1
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("file 1")
        async with session_factory() as session:
            service = WorkflowService(session)
            await save_run(session, run)
            await session.commit()
            parent = run.steps[1].tasks[0]
            task_config = routine.steps[1].tasks[0]
            executor = _SupersedingFanOutExecutor(session_factory)

            await executor._execute_fan_out(
                run,
                parent,
                task_config,
                service,
                AgentRunnerType.CLI_SUBPROCESS,
                run.agent_runner_config,
            )

        assert executor._agent.calls == 1
        assert executor._agent.replacement_attempt_id is not None
        async with session_factory() as verify_session:
            persisted = await WorkflowService(verify_session).get_run(run.id)
        child = next(
            task
            for step in persisted.steps
            for task in step.tasks
            if task.parent_task_id == parent.id
        )
        persisted_parent = next(
            task for step in persisted.steps for task in step.tasks if task.id == parent.id
        )
        assert child.status == TaskStatus.BUILDING
        assert child.attempts[-1].id == executor._agent.replacement_attempt_id
        assert child.attempts[-1].outcome is None
        assert persisted_parent.status == TaskStatus.FAN_OUT_RUNNING

    @pytest.mark.asyncio
    async def test_fan_out_child_prompt_does_not_follow_input_symlink_outside_worktree(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        worktree = tmp_path / "worktree"
        inputs = worktree / "inputs"
        inputs.mkdir(parents=True)
        outside = tmp_path / "outside.md"
        outside.write_text("TOP SECRET")
        (inputs / "linked.md").symlink_to(outside)

        routine = RoutineConfig(
            id="fan-out-symlink-containment",
            name="Fan-out Symlink Containment",
            steps=[
                StepConfig(
                    id="S-01",
                    title="Process",
                    tasks=[
                        TaskConfig(
                            id="T-01",
                            title="Process Each File",
                            requirements=[RequirementConfig(id="R1", desc="Child completes")],
                            fan_out={
                                "input_glob": "inputs/*.md",
                                "output_pattern": "output/{{item_stem}}.md",
                                "per_item_prompt": "Content: {{item_content}}",
                            },
                        )
                    ],
                )
            ],
        )
        run = create_run_from_routine(
            routine,
            repo_name="proj-1",
            source_branch="main",
            routine_source=RoutineSource.LOCAL,
            id_generator=iter(["run-symlink", "step-1", "task-1"]).__next__,
        )
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.execution_mode = "legacy"
        run.status = RunStatus.ACTIVE
        run.worktree_path = str(worktree)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run.agent_runner_config = {"command": "test-agent", "model": "test-model"}

        async with session_factory() as session:
            repo = RunRepository(session)
            await save_run(repo.session, run)
            await session.commit()

        executor = _FanOutExecutor(session_factory)
        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            parent_task = persisted_run.steps[0].tasks[0]
            await executor._execute_task(
                run=persisted_run,
                task_state=parent_task,
                service=service,
                agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                agent_runner_config=run.agent_runner_config,
            )

        child_prompt = next(prompt for prompt in executor._agent.prompts if "Input file:" in prompt)
        assert "TOP SECRET" not in child_prompt
        assert "Error reading inputs/linked.md" in child_prompt

    @pytest.mark.asyncio
    async def test_fan_out_child_resolves_item_path_in_prompt_and_auto_verify(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("first")

        routine = RoutineConfig(
            id="fan-out-item-path",
            name="Fan-out Item Path",
            steps=[
                StepConfig(
                    id="S-01",
                    title="Process",
                    tasks=[
                        TaskConfig(
                            id="T-01",
                            title="Process Each File",
                            requirements=[RequirementConfig(id="R1", desc="Child completes")],
                            fan_out={
                                "input_glob": "output/step-*.md",
                                "output_pattern": "output/processed/{{item_stem}}-result.md",
                                "per_item_prompt": (
                                    "Read {{item_path}} and write the result to {{output_path}}"
                                ),
                                "auto_verify": {
                                    "items": [
                                        {
                                            "id": "item_path_and_output",
                                            "cmd": (
                                                'test "{{item_path}}" = "output/step-01.md" '
                                                '&& test -f "{{output_path}}"'
                                            ),
                                        }
                                    ]
                                },
                            },
                        )
                    ],
                )
            ],
        )
        run = create_run_from_routine(
            routine,
            repo_name="proj-1",
            source_branch="main",
            routine_source=RoutineSource.LOCAL,
            id_generator=iter(["run-item-path", "step-1", "task-1"]).__next__,
        )
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.execution_mode = "legacy"
        run.status = RunStatus.ACTIVE
        run.worktree_path = str(tmp_path)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run.agent_runner_config = {"command": "test-agent", "model": "test-model"}

        async with session_factory() as session:
            repo = RunRepository(session)
            await save_run(repo.session, run)
            await session.commit()

        executor = _FanOutExecutor(session_factory)
        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            parent_task = persisted_run.steps[0].tasks[0]
            await executor._execute_task(
                run=persisted_run,
                task_state=parent_task,
                service=service,
                agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                agent_runner_config=run.agent_runner_config,
            )

        child_prompt = next(prompt for prompt in executor._agent.prompts if "Input file:" in prompt)
        assert "Read output/step-01.md and write the result" in child_prompt
        assert "{{item_path}}" not in child_prompt

        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            children = [
                task
                for step in persisted_run.steps
                for task in step.tasks
                if task.parent_task_id == parent_task.id
            ]
            assert len(children) == 1
            assert children[0].status == TaskStatus.COMPLETED
            assert children[0].attempts[0].auto_verify_results[0]["cmd"] == (
                'test "output/step-01.md" = "output/step-01.md" '
                '&& test -f "output/processed/step-01-result.md"'
            )

    @pytest.mark.asyncio
    async def test_fan_out_execution_persists_children_parent_attempt_and_parent_verification(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        """Fan-out execution should persist child attempts and drive parent verification."""
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("first")
        (output_dir / "step-02.md").write_text("second")

        routine = RoutineConfig(
            id="fan-out-parent-verify",
            name="Fan-out Parent Verify",
            steps=[
                StepConfig(
                    id="S-01",
                    title="Process",
                    tasks=[
                        TaskConfig(
                            id="T-01",
                            title="Process Each File",
                            requirements=[
                                RequirementConfig(id="R1", desc="All child work is complete")
                            ],
                            fan_out={
                                "input_glob": "output/step-*.md",
                                "output_pattern": "output/processed/{{item_stem}}-result.md",
                                "per_item_prompt": "Write the processed result to {{output_path}}",
                                "max_attempts": 2,
                                "max_concurrent": 2,
                                "auto_verify": {
                                    "items": [
                                        {"id": "output_exists", "cmd": "test -f {{output_path}}"}
                                    ]
                                },
                            },
                            verifier={
                                "rubric": [
                                    {
                                        "id": "R1",
                                        "text": "All persisted child tasks completed successfully.",
                                    }
                                ]
                            },
                        )
                    ],
                )
            ],
        )
        run = create_run_from_routine(
            routine,
            repo_name="proj-1",
            source_branch="main",
            routine_source=RoutineSource.LOCAL,
            id_generator=iter(["run-regression", "step-1", "task-1"]).__next__,
        )
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.execution_mode = "legacy"
        run.status = RunStatus.ACTIVE
        run.worktree_path = str(tmp_path)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run.agent_runner_config = {"command": "test-agent", "model": "test-model"}

        async with session_factory() as session:
            repo = RunRepository(session)
            await save_run(repo.session, run)
            await session.commit()

        executor = _FanOutExecutor(session_factory)

        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            parent_task = persisted_run.steps[0].tasks[0]
            await executor._execute_task(
                run=persisted_run,
                task_state=parent_task,
                service=service,
                agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                agent_runner_config=run.agent_runner_config,
            )

        async with session_factory() as session:
            service = WorkflowService(session)
            detail = await get_task_detail(run.id, parent_task.id, service)
            assert detail.current_attempt == 1
            assert len(detail.attempts) == 1
            assert detail.attempts[0].has_output is True
            assert detail.status == TaskStatus.VERIFYING.value
            assert len(detail.fan_out_children) == 2
            assert all(child.id is not None for child in detail.fan_out_children)
            assert all(child.is_synthetic is False for child in detail.fan_out_children)
            parent_logs = await get_attempt_logs(run.id, parent_task.id, 1, service)
            assert parent_logs.output is not None
            assert "fan-out" in parent_logs.output.lower()

        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            children = [
                task
                for step in persisted_run.steps
                for task in step.tasks
                if task.parent_task_id == parent_task.id
            ]
            assert len(children) == 2
            assert all(child.current_attempt == 1 for child in children)
            assert all(len(child.attempts) == 1 for child in children)
            assert all(child.attempts[0].outcome == "passed" for child in children)
            assert all(child.status == TaskStatus.COMPLETED for child in children)
            child_logs = await get_attempt_logs(run.id, children[0].id, 1, service)
            assert child_logs.output is not None
            assert "built output/processed" in child_logs.output

            parent_task = await service.get_task(run.id, parent_task.id)
            persisted_run = await service.get_run(run.id)
            assert persisted_run.status == RunStatus.ACTIVE
            await executor._execute_task(
                run=persisted_run,
                task_state=parent_task,
                service=service,
                agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                agent_runner_config=run.agent_runner_config,
            )

        async with session_factory() as session:
            service = WorkflowService(session)
            parent = await service.get_task(run.id, parent_task.id)
            assert parent.status == TaskStatus.COMPLETED
            assert parent.current_attempt == 1
            assert len(parent.attempts) == 1
            assert parent.attempts[0].verifier_prompt is not None
            assert parent.attempts[0].grade_snapshot[0].grade == "A"
            assert parent.checklist[0].grade == "A"

    @pytest.mark.asyncio
    async def test_concurrent_fan_out_children_no_clobbering(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        """Concurrent children must all persist without clobbering each other.

        Regression test for the bug where concurrent children used repo.save(run)
        (full-run rewrite), causing later saves to overwrite earlier children's
        state. The fix uses fine-grained per-task DB updates instead.

        3 concurrent children are sufficient to prove the invariant; more adds
        wall-clock cost without increasing confidence.
        """
        # Create 3 input files to trigger 3 concurrent children
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        for i in range(1, 4):
            (output_dir / f"step-{i:02d}.md").write_text(f"content {i}")

        routine = RoutineConfig(
            id="fan-out-concurrency",
            name="Fan-out Concurrency Stress",
            steps=[
                StepConfig(
                    id="S-01",
                    title="Process",
                    tasks=[
                        TaskConfig(
                            id="T-01",
                            title="Process All Files Concurrently",
                            requirements=[RequirementConfig(id="R1", desc="All children complete")],
                            fan_out={
                                "input_glob": "output/step-*.md",
                                "output_pattern": "output/processed/{{item_stem}}-result.md",
                                "per_item_prompt": "Write the processed result to {{output_path}}",
                                "max_attempts": 2,
                                "max_concurrent": 3,  # all 3 run simultaneously
                                "auto_verify": {
                                    "items": [
                                        {"id": "output_exists", "cmd": "test -f {{output_path}}"}
                                    ]
                                },
                            },
                            verifier={
                                "rubric": [
                                    {
                                        "id": "R1",
                                        "text": "All children completed successfully.",
                                    }
                                ]
                            },
                        )
                    ],
                )
            ],
        )
        run = create_run_from_routine(
            routine,
            repo_name="proj-1",
            source_branch="main",
            routine_source=RoutineSource.LOCAL,
            id_generator=iter(["run-concurrency", "step-1", "task-1"]).__next__,
        )
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.execution_mode = "legacy"
        run.status = RunStatus.ACTIVE
        run.worktree_path = str(tmp_path)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run.agent_runner_config = {"command": "test-agent", "model": "test-model"}

        async with session_factory() as session:
            repo = RunRepository(session)
            await save_run(repo.session, run)
            await session.commit()

        executor = _FanOutExecutor(session_factory)

        # Execute the fan-out task (all 6 children run concurrently)
        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            parent_task = persisted_run.steps[0].tasks[0]
            await executor._execute_task(
                run=persisted_run,
                task_state=parent_task,
                service=service,
                agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                agent_runner_config=run.agent_runner_config,
            )

        # Verify: all 3 children persisted with correct state
        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            children = [
                task
                for step in persisted_run.steps
                for task in step.tasks
                if task.parent_task_id == parent_task.id
            ]

            # Core assertion: no children lost to clobbering
            assert len(children) == 3, (
                f"Expected 3 children but found {len(children)} — "
                f"concurrent saves likely clobbered sibling rows"
            )

            # Each child has unique input/output and completed successfully
            inputs = set()
            outputs = set()
            for child in children:
                assert child.status == TaskStatus.COMPLETED, (
                    f"Child {child.fan_out_index} status={child.status}, expected COMPLETED"
                )
                assert len(child.attempts) == 1
                assert child.attempts[0].outcome == "passed"
                assert child.attempts[0].auto_verify_results is not None
                assert len(child.attempts[0].auto_verify_results) == 1
                assert child.attempts[0].auto_verify_results[0]["passed"] is True
                inputs.add(child.fan_out_input)
                outputs.add(child.fan_out_output)

            # All 3 inputs and outputs are distinct (no duplication/clobbering)
            assert len(inputs) == 3, f"Duplicate inputs: {inputs}"
            assert len(outputs) == 3, f"Duplicate outputs: {outputs}"

            # Parent moved to VERIFYING (has outer rubric)
            parent = await service.get_task(run.id, parent_task.id)
            assert parent.status == TaskStatus.VERIFYING
            assert parent.current_attempt == 1

            # Output files actually created on disk
            processed_dir = tmp_path / "output" / "processed"
            assert processed_dir.exists()
            result_files = sorted(processed_dir.glob("*.md"))
            assert len(result_files) == 3, (
                f"Expected 3 output files, found {len(result_files)}: {result_files}"
            )

    @pytest.mark.asyncio
    async def test_task_detail_does_not_synthesize_children_after_parent_execution(
        self,
        session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        """Task detail should expose missing persisted children after execution states."""
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        (output_dir / "step-01.md").write_text("first")

        routine = _load_routine("fan-out-test")
        run = _make_fan_out_run(routine, str(tmp_path), run_id="run-no-children")
        run.steps[1].tasks[0].status = TaskStatus.COMPLETED

        repo = RunRepository(session)
        await save_run(repo.session, run)
        await session.commit()

        detail = await get_task_detail(run.id, run.steps[1].tasks[0].id, WorkflowService(session))
        assert detail.status == TaskStatus.COMPLETED.value
        assert detail.fan_out_children == []

    @pytest.mark.asyncio
    async def test_zero_child_fan_out_with_rubric_moves_parent_to_verifying(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        """A rubric-bearing fan-out parent should still verify when no inputs match."""
        routine = RoutineConfig(
            id="fan-out-zero-inputs",
            name="Fan-out Zero Inputs",
            steps=[
                StepConfig(
                    id="S-01",
                    title="Process",
                    tasks=[
                        TaskConfig(
                            id="T-01",
                            title="Process Each File",
                            requirements=[
                                RequirementConfig(
                                    id="R1", desc="Explain why no files were processed"
                                )
                            ],
                            fan_out={
                                "input_glob": "output/step-*.md",
                                "output_pattern": "output/processed/{{item_stem}}-result.md",
                                "per_item_prompt": "Write the processed result to {{output_path}}",
                            },
                            verifier={
                                "rubric": [
                                    {
                                        "id": "R1",
                                        "text": "Requirement is graded even when no children exist.",
                                    }
                                ]
                            },
                        )
                    ],
                )
            ],
        )
        run = create_run_from_routine(
            routine,
            repo_name="proj-1",
            source_branch="main",
            routine_source=RoutineSource.LOCAL,
            id_generator=iter(["run-zero", "step-1", "task-1"]).__next__,
        )
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.execution_mode = "legacy"
        run.status = RunStatus.ACTIVE
        run.worktree_path = str(tmp_path)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run.agent_runner_config = {"command": "test-agent", "model": "test-model"}

        async with session_factory() as session:
            repo = RunRepository(session)
            await save_run(repo.session, run)
            await session.commit()

        executor = _FanOutExecutor(session_factory)

        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            parent_task = persisted_run.steps[0].tasks[0]
            await executor._execute_task(
                run=persisted_run,
                task_state=parent_task,
                service=service,
                agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                agent_runner_config=run.agent_runner_config,
            )

        async with session_factory() as session:
            service = WorkflowService(session)
            parent = await service.get_task(run.id, parent_task.id)
            assert parent.status == TaskStatus.VERIFYING
            assert parent.current_attempt == 1
            assert len(parent.attempts) == 1

            detail = await get_task_detail(run.id, parent_task.id, service)
            assert detail.fan_out_children == []

    @pytest.mark.asyncio
    async def test_fan_out_pauses_cleanly_when_run_paused_mid_execution(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        """Children must not burn retries when the run is paused mid-fan-out.

        Regression test: previously, if the run was paused while fan-out
        children were executing, remaining children would hit
        InvalidTransitionError(paused -> start_fan_out_child_task) and
        exhaust all retry attempts.  The fix detects the paused state and
        stops the fan-out cleanly, leaving the parent in FAN_OUT_RUNNING
        so it can be resumed later.
        """
        output_dir = tmp_path / "output"
        output_dir.mkdir()
        for i in range(1, 5):
            (output_dir / f"step-{i:02d}.md").write_text(f"content {i}")

        routine = RoutineConfig(
            id="fan-out-pause-test",
            name="Fan-out Pause Resilience",
            steps=[
                StepConfig(
                    id="S-01",
                    title="Process",
                    tasks=[
                        TaskConfig(
                            id="T-01",
                            title="Process Files",
                            requirements=[RequirementConfig(id="R1", desc="All done")],
                            fan_out={
                                "input_glob": "output/step-*.md",
                                "output_pattern": "output/processed/{{item_stem}}-result.md",
                                "per_item_prompt": "Write the processed result to {{output_path}}",
                                "max_attempts": 4,
                                "max_concurrent": 1,  # sequential so we can pause between children
                                "auto_verify": {
                                    "items": [
                                        {"id": "output_exists", "cmd": "test -f {{output_path}}"}
                                    ]
                                },
                            },
                        )
                    ],
                )
            ],
        )
        run = create_run_from_routine(
            routine,
            repo_name="proj-1",
            source_branch="main",
            routine_source=RoutineSource.LOCAL,
            id_generator=iter(["run-pause", "step-1", "task-1"]).__next__,
        )
        run.routine_embedded = routine.model_dump(mode="json", by_alias=True)
        run.execution_mode = "legacy"
        run.status = RunStatus.ACTIVE
        run.worktree_path = str(tmp_path)
        run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
        run.agent_runner_config = {"command": "test-agent", "model": "test-model"}

        async with session_factory() as session:
            repo = RunRepository(session)
            await save_run(repo.session, run)
            await session.commit()

        # Agent that pauses the run after the first child completes
        children_started = 0

        class _PausingAgent:
            async def execute(
                self,
                context: ExecutionContext,
                on_checklist_update: object = None,  # noqa: ARG002
                on_submit: object = None,  # noqa: ARG002
                on_output: object = None,  # noqa: ARG002
                on_grade: object = None,  # noqa: ARG002
                on_agent_metadata: object = None,  # noqa: ARG002
                on_escalation: object = None,  # noqa: ARG002
            ) -> ExecutionResult:
                nonlocal children_started
                children_started += 1
                if children_started == 1:
                    # First child: produce output normally
                    match = re.search(r"^Output file: (.+)$", context.prompt, re.MULTILINE)
                    assert match is not None
                    output_rel = match.group(1).strip()
                    output_path = Path(context.working_dir) / output_rel
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_text(f"processed {output_rel}")
                    # Now pause the run so subsequent children can't start
                    async with session_factory() as sess:
                        svc = WorkflowService(sess)
                        await svc.apply_pause_run("run-pause", reason="test_pause")
                        await sess.commit()
                    return ExecutionResult(success=True, output_lines=[f"built {output_rel}"])
                # Should never reach here — children should stop before executing
                raise AssertionError("Agent called after run was paused")

        class _PausingExecutor(AgentRunnerExecutor):
            def __init__(self, sf: async_sessionmaker[AsyncSession]) -> None:
                super().__init__(
                    session_factory=sf, service_factory=_minimal_service_factory, spawn_agents=False
                )
                self._agent = _PausingAgent()

            def _create_agent(self, *args: object, **kwargs: object) -> _PausingAgent:
                return self._agent

        executor = _PausingExecutor(session_factory)

        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            parent_task = persisted_run.steps[0].tasks[0]
            await executor._execute_task(
                run=persisted_run,
                task_state=parent_task,
                service=service,
                agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
                agent_runner_config=run.agent_runner_config,
            )

        # Verify: parent stays in FAN_OUT_RUNNING (not FAILED)
        async with session_factory() as session:
            service = WorkflowService(session)
            persisted_run = await service.get_run(run.id)
            parent = None
            completed_children = []
            non_completed_children = []
            for step in persisted_run.steps:
                for t in step.tasks:
                    if t.id == parent_task.id:
                        parent = t
                    elif t.parent_task_id == parent_task.id:
                        if t.status == TaskStatus.COMPLETED:
                            completed_children.append(t)
                        else:
                            non_completed_children.append(t)

            assert parent is not None
            assert parent.status == TaskStatus.FAN_OUT_RUNNING, (
                f"Parent should stay FAN_OUT_RUNNING for resumption, got {parent.status}"
            )

            # First child completed successfully
            assert len(completed_children) == 1
            assert completed_children[0].attempts[0].outcome == "passed"

            # Remaining children should NOT have burned through retries
            for child in non_completed_children:
                assert child.current_attempt <= 1, (
                    f"Child {child.fan_out_index} has {child.current_attempt} "
                    f"attempts — should not burn retries when run is paused"
                )


# ---------------------------------------------------------------------------
# Template resolution tests (pure functions, but tested with real files)
# ---------------------------------------------------------------------------


class TestTemplateResolution:
    def test_resolve_template_with_variables(self) -> None:
        """resolve_template should substitute {{variable}} placeholders."""
        result = resolve_template(
            "Process {{feature}} in {{mode}}",
            variables={"feature": "auth", "mode": "strict"},
        )
        assert result == "Process auth in strict"

    def test_resolve_template_file_reference(self, tmp_path: Path) -> None:
        """resolve_template should read file content for {{file:path}}."""
        (tmp_path / "notes.md").write_text("Important notes here")
        result = resolve_template(
            "Context: {{file:notes.md}}",
            worktree_path=str(tmp_path),
        )
        assert result == "Context: Important notes here"

    def test_resolve_template_file_not_found(self, tmp_path: Path) -> None:
        """resolve_template should insert a placeholder for missing files."""
        result = resolve_template(
            "Context: {{file:missing.md}}",
            worktree_path=str(tmp_path),
        )
        assert "[File not found: missing.md]" in result

    def test_derive_output_path(self) -> None:
        """derive_output_path should replace {{item_stem}} with the input file stem."""
        result = derive_output_path(
            "output/processed/{{item_stem}}-result.md",
            "output/step-01.md",
        )
        assert result == "output/processed/step-01-result.md"

    def test_derive_output_path_with_variables(self) -> None:
        """derive_output_path should resolve remaining variables after item_stem."""
        result = derive_output_path(
            "output/{{version}}/{{item_stem}}.txt",
            "src/main.py",
            variables={"version": "v2"},
        )
        assert result == "output/v2/main.txt"
