"""Persist and replay accepted repeat/conditional progression through public paths."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchestrator.config import AgentRunnerType, ChecklistStatus, Priority, RunStatus, TaskStatus
from orchestrator.db import (
    create_engine,
    create_session_factory,
    init_db,
    SqliteEventStore,
    ProjectionRegistry,
    RunStateProjector,
    TaskStateProjector,
)
from orchestrator.state import Attempt, ChecklistItem, Run, StepState, TaskState
from orchestrator.workflow import WorkflowService, deserialize_event


@pytest.mark.asyncio
async def test_service_verification_progression_consumes_observed_artifact(tmp_path: Path) -> None:
    await _assert_artifact_progression(tmp_path, "verify")


@pytest.mark.asyncio
async def test_service_force_accept_progression_consumes_observed_artifact(tmp_path: Path) -> None:
    await _assert_artifact_progression(tmp_path, "force_accept")


@pytest.mark.asyncio
async def test_service_recovery_skip_progression_consumes_observed_artifact(tmp_path: Path) -> None:
    await _assert_artifact_progression(tmp_path, "recovery_skip")


async def _assert_artifact_progression(tmp_path: Path, action: str) -> None:
    artifact = "CONFLICTS.md"
    condition = "has_unresolved_conflicts"
    (tmp_path / artifact).write_text("- [ ] unresolved item\n")
    engine = create_engine(str(tmp_path / "proof.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run = verifying_run()
    run.current_step_index = 1
    run.worktree_path = str(tmp_path)
    if action == "recovery_skip":
        run.steps[0].tasks[0].status = TaskStatus.RECOVERING
    run.steps.insert(
        0,
        StepState(
            id="first",
            config_id="first",
            completed=True,
            tasks=[
                TaskState(id="previous", config_id="previous", status=TaskStatus.COMPLETED),
            ],
        ),
    )
    run.routine_embedded = {
        "id": "r",
        "name": "r",
        "steps": [
            {
                "id": "first",
                "title": "First",
                "tasks": [{"id": "previous", "title": "Previous", "task_context": "Previous"}],
            },
            {
                "id": "s",
                "title": "Second",
                "tasks": [{"id": "t", "title": "Task", "task_context": "Task"}],
                "transitions": {
                    "on_condition": [
                        {"condition": condition, "target": "first", "max_iterations": 3}
                    ]
                },
            },
        ],
    }
    async with factory() as session:
        service = WorkflowService(session)
        await service.create_run(run)
        await service.apply_start_run(run.id)
        if action == "verify":
            await service.complete_verification(run.id, "task")
        elif action == "force_accept":
            await service.force_accept_task(run.id, "task", "operator")
        else:
            await service.complete_recovery_skip(run.id, "task", "accepted")
        current = await service.get_run(run.id)
        assert current.status == RunStatus.ACTIVE
        assert current.current_step_index == 0
        assert current.steps[0].tasks[0].status == TaskStatus.PENDING
        events = await SqliteEventStore(session).get_stream(run.id)
        assert any(event.event_type == "run_step_backward" for event in events)
        assert current.steps[1].tasks[0].attempts == []
        assert current.steps[1].tasks[0].current_attempt == 0
        assert current.steps[1].tasks[0].checklist[0].grade is None
        accepted = [deserialize_event(event.event_type, event.payload) for event in events]
    # Files are observations at acceptance. Replay must not reread their new value.
    (tmp_path / artifact).write_text("- [x] resolved later\n")
    replay_engine = create_engine(":memory:")
    await init_db(replay_engine)
    replay_factory = create_session_factory(replay_engine)
    async with replay_factory() as session:
        registry = ProjectionRegistry()
        registry.register(RunStateProjector())
        registry.register(TaskStateProjector())
        await registry.rebuild_all(accepted, session)
        await session.commit()
        replayed = await WorkflowService(session).get_run(run.id)
        assert replayed.steps == current.steps
        assert replayed.current_step_index == current.current_step_index
        assert replayed.transition_tracker == current.transition_tracker
    await replay_engine.dispose()
    await engine.dispose()


@pytest.mark.asyncio
async def test_verification_enters_repeat_before_evaluating_item_condition(tmp_path: Path) -> None:
    engine = create_engine(str(tmp_path / "repeat-after-verification.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run = verifying_run()
    run.config = {"items": ["one", "two"]}
    run.steps.append(
        StepState(
            id="repeat", config_id="repeat", tasks=[TaskState(id="original", config_id="repeated")]
        )
    )
    run.routine_embedded = {
        "id": "r",
        "name": "r",
        "steps": [
            {
                "id": "s",
                "title": "First",
                "tasks": [{"id": "t", "title": "Task", "task_context": "Task"}],
            },
            {
                "id": "repeat",
                "title": "Repeated",
                "condition": {"repeat_for": "item in context.items", "when": "{{item}} == 'two'"},
                "tasks": [{"id": "repeated", "title": "Repeated", "task_context": "Repeated"}],
            },
        ],
    }
    async with factory() as session:
        service = WorkflowService(session)
        await service.create_run(run)
        await service.apply_start_run(run.id)
        await service.complete_verification(run.id, "task")
        current = await service.get_run(run.id)
        assert current.status == RunStatus.ACTIVE
        assert len(current.steps) == 3
        assert current.current_step_index == 2
        assert current.steps[1].skipped
        assert not current.steps[2].skipped
        selected = current.steps[2].tasks[0].id
        await service.start_task(run.id, selected)
        await service.force_accept_task(run.id, selected, "operator")
        current = await service.get_run(run.id)
        assert current.status == RunStatus.COMPLETED
        assert not current.steps[2].skipped
    await engine.dispose()


@pytest.mark.asyncio
async def test_configured_forward_jump_persists_exact_destination_and_replays(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "forward.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run = verifying_run()
    run.steps.extend(
        [
            StepState(
                id="middle",
                config_id="middle",
                tasks=[TaskState(id="middle-task", config_id="middle-task")],
            ),
            StepState(
                id="last",
                config_id="last",
                tasks=[TaskState(id="last-task", config_id="last-task")],
            ),
        ]
    )
    run.routine_embedded = {
        "id": "r",
        "name": "r",
        "steps": [
            {
                "id": "s",
                "title": "First",
                "tasks": [{"id": "t", "title": "Task", "task_context": "Task"}],
                "transitions": {
                    "on_condition": [
                        {
                            "condition": "super_parent_has_unresolved_inventory",
                            "target": "last",
                            "max_iterations": 1,
                        }
                    ]
                },
            },
            {
                "id": "middle",
                "title": "Middle",
                "tasks": [{"id": "middle-task", "title": "Middle", "task_context": "Middle"}],
            },
            {
                "id": "last",
                "title": "Last",
                "tasks": [{"id": "last-task", "title": "Last", "task_context": "Last"}],
            },
        ],
    }
    run.oversight_state = {"target_inventory": [{"id": "INV-1", "resolved": False}]}
    async with factory() as session:
        service = WorkflowService(session)
        await service.create_run(run)
        await service.apply_start_run(run.id)
        await service.complete_verification(run.id, "task")
        current = await service.get_run(run.id)
        assert current.current_step_index == 2
        assert current.transition_tracker is not None
        assert current.transition_tracker.counts == {"s->last": 1}
        await service.start_task(run.id, "last-task")
        current = await service.get_run(run.id)
        stored = await SqliteEventStore(session).get_stream(run.id)
        accepted = [deserialize_event(event.event_type, event.payload) for event in stored]
        forward = next(event for event in accepted if event.event_type == "run_step_advanced")
        assert forward.transition_tracker == {"counts": {"s->last": 1}}
    replay_engine = create_engine(":memory:")
    await init_db(replay_engine)
    replay_factory = create_session_factory(replay_engine)
    async with replay_factory() as session:
        registry = ProjectionRegistry()
        registry.register(RunStateProjector())
        registry.register(TaskStateProjector())
        await registry.rebuild_all(accepted, session)
        await session.commit()
        replayed = await WorkflowService(session).get_run(run.id)
        assert replayed.current_step_index == 2
        assert replayed.steps == current.steps
        assert replayed.transition_tracker == current.transition_tracker
    await replay_engine.dispose()
    await engine.dispose()


@pytest.mark.asyncio
async def test_conditional_next_persists_owner_accounting(tmp_path: Path) -> None:
    await _assert_conditional_destination_accounting(tmp_path, "next", 1)


@pytest.mark.asyncio
async def test_conditional_self_loop_persists_owner_accounting_and_exhausts_budget(
    tmp_path: Path,
) -> None:
    await _assert_conditional_destination_accounting(tmp_path, "s", 0)


async def _assert_conditional_destination_accounting(
    tmp_path: Path, target: str, expected_index: int
) -> None:
    engine = create_engine(str(tmp_path / f"{target}.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run = verifying_run()
    run.oversight_state = {"target_inventory": [{"id": "INV-1", "resolved": False}]}
    run.steps.append(
        StepState(
            id="next-step", config_id="next", tasks=[TaskState(id="next-task", config_id="n")]
        )
    )
    run.routine_embedded = {
        "id": "r",
        "name": "r",
        "steps": [
            {
                "id": "s",
                "title": "Source",
                "tasks": [{"id": "t", "title": "Task", "task_context": "Task"}],
                "transitions": {
                    "on_condition": [
                        {
                            "condition": "super_parent_has_unresolved_inventory",
                            "target": target,
                            "max_iterations": 1,
                        }
                    ]
                },
            },
            {
                "id": "next",
                "title": "Next",
                "tasks": [{"id": "n", "title": "Next", "task_context": "Next"}],
            },
        ],
    }
    async with factory() as session:
        service = WorkflowService(session)
        await service.create_run(run)
        await service.apply_start_run(run.id)
        await service.complete_verification(run.id, "task")
        current = await service.get_run(run.id)
        assert current.current_step_index == expected_index
        assert current.transition_tracker is not None
        assert current.transition_tracker.counts == {f"s->{target}": 1}
        stored = await SqliteEventStore(session).get_stream(run.id)
        accepted = [deserialize_event(event.event_type, event.payload) for event in stored]
        progression = next(
            event
            for event in accepted
            if event.event_type in {"run_step_advanced", "run_step_backward"}
        )
        assert progression.transition_tracker == {"counts": {f"s->{target}": 1}}

        if target == "s":
            await service.start_task(run.id, "task")
            await service.force_accept_task(run.id, "task", "operator")
            after_rejection = await service.get_run(run.id)
            assert after_rejection.transition_tracker == current.transition_tracker
            later = await SqliteEventStore(session).get_stream(run.id)
            assert sum(event.event_type == "run_step_backward" for event in later) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_unconditional_on_complete_does_not_fabricate_conditional_accounting(
    tmp_path: Path,
) -> None:
    engine = create_engine(str(tmp_path / "unconditional.db"))
    await init_db(engine)
    factory = create_session_factory(engine)
    run = verifying_run()
    run.steps.append(
        StepState(
            id="next-step", config_id="next", tasks=[TaskState(id="next-task", config_id="n")]
        )
    )
    run.routine_embedded = {
        "id": "r",
        "name": "r",
        "steps": [
            {
                "id": "s",
                "title": "Source",
                "tasks": [{"id": "t", "title": "Task", "task_context": "Task"}],
                "transitions": {"on_complete": "next"},
            },
            {
                "id": "next",
                "title": "Next",
                "tasks": [{"id": "n", "title": "Next", "task_context": "Next"}],
            },
        ],
    }
    async with factory() as session:
        service = WorkflowService(session)
        await service.create_run(run)
        await service.apply_start_run(run.id)
        await service.complete_verification(run.id, "task")
        current = await service.get_run(run.id)
        assert current.current_step_index == 1
        assert current.transition_tracker is None or current.transition_tracker.counts == {}
        stored = await SqliteEventStore(session).get_stream(run.id)
        accepted = [deserialize_event(event.event_type, event.payload) for event in stored]
        forward = next(event for event in accepted if event.event_type == "run_step_advanced")
        assert forward.transition_tracker is None
    await engine.dispose()


def verifying_run() -> Run:
    now = datetime(2026, 9, 26, tzinfo=UTC)
    return Run(
        id="guarded",
        repo_name="disposable",
        execution_mode="legacy",
        status=RunStatus.ACTIVE,
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        steps=[
            StepState(
                id="step",
                config_id="s",
                tasks=[
                    TaskState(
                        id="task",
                        config_id="t",
                        status=TaskStatus.VERIFYING,
                        current_attempt=1,
                        max_attempts=1,
                        attempts=[Attempt(id="attempt", attempt_num=1, started_at=now)],
                        checklist=[
                            ChecklistItem(
                                req_id="r",
                                desc="required",
                                priority=Priority.CRITICAL,
                                status=ChecklistStatus.DONE,
                                grade="A",
                            )
                        ],
                    )
                ],
            )
        ],
        created_at=now,
        updated_at=now,
    )
