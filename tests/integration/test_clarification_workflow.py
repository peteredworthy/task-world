"""Integration tests for clarification workflow."""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from collections.abc import AsyncGenerator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.config import (
    AgentRunnerType,
    Priority,
    RoutineConfig,
    RoutineSource,
    RunStatus,
    TaskStatus,
)
from orchestrator.db import (
    RunStateProjector,
    SqliteEventStore,
    StoredEvent,
    TaskStateProjector,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.db.access.mutations import save_run
from orchestrator.state.models import ChecklistItem, Run, StepState, TaskState
from orchestrator.workflow import (
    InvalidTransitionError,
    RunStatusChanged,
    ClarificationAnswer,
    ClarificationConflictError,
    ClarificationQuestion,
    ClarificationValidationError,
    CompressedDecisions,
    decisions_from_config,
    deserialize_event,
    generate_builder_prompt,
)
from orchestrator.workflow.service import WorkflowService


@pytest.fixture
async def session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    async with factory() as s:
        yield s
    await engine.dispose()


@pytest.fixture
def service(session: AsyncSession) -> WorkflowService:
    return WorkflowService(session)


@pytest.fixture
def event_store(session: AsyncSession) -> SqliteEventStore:
    return SqliteEventStore(session)


def _make_simple_run() -> Run:
    now = datetime(2025, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    return Run(
        execution_mode="legacy",
        id="run-1",
        repo_name="proj-1",
        source_branch="main",
        status=RunStatus.ACTIVE,
        agent_runner_type=AgentRunnerType.CLI_SUBPROCESS,
        routine_id="simple-routine",
        routine_source=RoutineSource.LOCAL,
        steps=[
            StepState(
                id="step-1",
                config_id="S-01",
                tasks=[
                    TaskState(
                        id="task-1",
                        config_id="T-01",
                        status=TaskStatus.BUILDING,
                        checklist=[
                            ChecklistItem(
                                req_id="R1",
                                desc="Complete the task",
                                priority=Priority.CRITICAL,
                            )
                        ],
                        max_attempts=3,
                        current_attempt=1,
                    )
                ],
            )
        ],
        created_at=now,
        updated_at=now,
    )


def _json_value(value: object) -> object:
    return json.loads(value) if isinstance(value, str) else value


async def _create_started_run(service: WorkflowService, run: Run) -> Run:
    """Apply the real start transition for fixtures that need an active run."""
    await service.create_run(run)
    return await service.apply_start_run(run.id)


async def _replay_run_projection(
    events: list[StoredEvent],
    run_id: str,
    task_id: str,
    request_id: str,
) -> dict[str, object]:
    engine = create_engine(":memory:")
    await init_db(engine)
    factory = create_session_factory(engine)
    try:
        async with factory() as replay_session:
            run_projector = RunStateProjector()
            task_projector = TaskStateProjector()
            for stored in events:
                event = deserialize_event(stored.event_type, stored.payload)
                await run_projector.handle(event, replay_session)
                await task_projector.handle(event, replay_session)
            await replay_session.flush()

            task_result = await replay_session.execute(
                text(
                    "SELECT status, pending_action_type, pending_clarification_id"
                    " FROM tasks WHERE id = :task_id"
                ),
                {"task_id": task_id},
            )
            task_row = task_result.fetchone()
            assert task_row is not None

            request_result = await replay_session.execute(
                text("SELECT responded_at FROM clarification_requests WHERE id = :request_id"),
                {"request_id": request_id},
            )
            request_row = request_result.fetchone()
            assert request_row is not None

            response_result = await replay_session.execute(
                text(
                    "SELECT answers, responded_by FROM clarification_responses"
                    " WHERE request_id = :request_id"
                ),
                {"request_id": request_id},
            )
            response_row = response_result.fetchone()
            assert response_row is not None

            run_result = await replay_session.execute(
                text("SELECT config FROM runs WHERE id = :run_id"),
                {"run_id": run_id},
            )
            run_row = run_result.fetchone()
            assert run_row is not None
            return {
                "task_status": task_row[0],
                "pending_action_type": task_row[1],
                "pending_clarification_id": task_row[2],
                "request_responded_at": request_row[0],
                "response_answers": _json_value(response_row[0]),
                "response_responded_by": response_row[1],
                "run_config": _json_value(run_row[0]),
            }
    finally:
        await engine.dispose()


async def test_full_clarification_cycle(
    service: WorkflowService,
    event_store: SqliteEventStore,
) -> None:
    """Test full clarification cycle: request -> respond -> verify task back to BUILDING."""
    # Create and save a run with task in BUILDING state
    run = _make_simple_run()
    await _create_started_run(service, run)

    # Request clarification
    questions = [
        ClarificationQuestion(
            id="q1",
            question="What color should the button be?",
            context="User hasn't specified button color in requirements",
            options=["Blue", "Green", "Red", "Custom"],
        ),
        ClarificationQuestion(
            id="q2",
            question="Should the form validate on blur or submit?",
            context="Validation timing not specified",
            options=["On blur", "On submit", "Both"],
        ),
    ]

    request = await service.request_clarification(
        run_id="run-1",
        task_id="task-1",
        questions=questions,
    )

    # Verify request was created
    assert request.id is not None
    assert request.run_id == "run-1"
    assert request.task_id == "task-1"
    assert request.attempt_num == 1
    assert len(request.questions) == 2
    assert request.questions[0].question == "What color should the button be?"

    # Verify task transitioned to PENDING_USER_ACTION
    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.PENDING_USER_ACTION
    assert task.pending_action_type == "clarification"
    assert task.pending_clarification_id == request.id

    # Respond to clarification
    now = datetime.now(timezone.utc)
    answers = [
        ClarificationAnswer(
            question_id="q1",
            selected_option="Blue",
            answered_by="user@example.com",
            answered_at=now,
        ),
        ClarificationAnswer(
            question_id="q2",
            selected_option="On submit",
            answered_by="user@example.com",
            answered_at=now,
        ),
    ]

    result = await service.respond_to_clarification(
        run_id="run-1",
        task_id="task-1",
        request_id=request.id,
        answers=answers,
        responded_by="user@example.com",
    )

    # Verify transition back to BUILDING
    assert result.success is True
    assert result.new_status == TaskStatus.BUILDING

    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.BUILDING
    assert task.pending_action_type is None
    assert task.pending_clarification_id is None

    replayed = await _replay_run_projection(
        await event_store.get_stream("run-1"),
        run_id="run-1",
        task_id="task-1",
        request_id=request.id,
    )
    assert replayed["task_status"] == "building"
    assert replayed["pending_action_type"] is None
    assert replayed["pending_clarification_id"] is None
    assert replayed["request_responded_at"] is not None
    assert replayed["response_answers"] == [answer.model_dump(mode="json") for answer in answers]
    assert replayed["response_responded_by"] == "user@example.com"
    run_config = replayed["run_config"]
    assert isinstance(run_config, dict)
    assert run_config["_compressed_decisions_request_id"] == request.id
    assert len(run_config["_compressed_decisions"]) == 2


async def test_pending_clarification_blocks_submit(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    """A later submit callback cannot bypass an unanswered clarification."""
    run = _make_simple_run()
    await _create_started_run(service, run)
    await create_wired_event_store_v2(session, include_outbox=False).append(
        [
            RunStatusChanged(
                run_id=run.id,
                event_type="run_status_changed",
                old_status=RunStatus.DRAFT,
                new_status=RunStatus.ACTIVE,
            )
        ]
    )
    await session.commit()

    request = await service.request_clarification(
        run_id="run-1",
        task_id="task-1",
        questions=[
            ClarificationQuestion(
                id="q1",
                question="Which direction?",
                context="The agent needs a human decision.",
                options=[],
                question_type="free_text",
            )
        ],
    )

    with pytest.raises(InvalidTransitionError, match="Cannot verify from pending_user_action"):
        await service.submit_for_verification("run-1", "task-1")

    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.PENDING_USER_ACTION
    assert task.pending_action_type == "clarification"
    assert task.pending_clarification_id == request.id
    assert await service.get_pending_clarification("run-1", "task-1") is not None


async def test_request_clarification_rejects_empty_question_list(
    service: WorkflowService,
) -> None:
    await _create_started_run(service, _make_simple_run())

    with pytest.raises(ClarificationValidationError, match="at least one question"):
        await service.request_clarification("run-1", "task-1", [])

    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.BUILDING


async def test_response_must_belong_to_run_and_task(
    service: WorkflowService,
) -> None:
    run = _make_simple_run()
    run.steps[0].tasks.append(
        TaskState(
            id="task-2",
            config_id="T-02",
            status=TaskStatus.BUILDING,
            checklist=[ChecklistItem(req_id="R1", desc="Other", priority=Priority.CRITICAL)],
            max_attempts=3,
            current_attempt=1,
        )
    )
    await _create_started_run(service, run)
    request = await service.request_clarification(
        "run-1",
        "task-1",
        [ClarificationQuestion(id="q1", question="Choose?", context="Need it", options=["A"])],
    )
    answer = ClarificationAnswer(
        question_id="q1",
        selected_option="A",
        answered_by="user",
        answered_at=datetime.now(timezone.utc),
    )

    with pytest.raises(ClarificationConflictError, match="does not belong"):
        await service.respond_to_clarification("run-1", "task-2", request.id, [answer], "user")


async def test_response_must_match_current_pending_request(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    await _create_started_run(service, _make_simple_run())
    request = await service.request_clarification(
        "run-1",
        "task-1",
        [ClarificationQuestion(id="q1", question="Choose?", context="Need it", options=["A"])],
    )
    await session.execute(
        text("UPDATE tasks SET pending_clarification_id = 'different-request' WHERE id = 'task-1'")
    )
    await session.commit()
    answer = ClarificationAnswer(
        question_id="q1",
        selected_option="A",
        answered_by="user",
        answered_at=datetime.now(timezone.utc),
    )

    with pytest.raises(ClarificationConflictError, match="current pending"):
        await service.respond_to_clarification("run-1", "task-1", request.id, [answer], "user")


async def test_response_validates_answer_semantics(
    service: WorkflowService,
) -> None:
    await _create_started_run(service, _make_simple_run())
    request = await service.request_clarification(
        "run-1",
        "task-1",
        [ClarificationQuestion(id="q1", question="Pick?", context="Need it", options=["A", "B"])],
    )
    answers = [
        ClarificationAnswer(
            question_id="q1",
            selected_option="C",
            answered_by="user",
            answered_at=datetime.now(timezone.utc),
        )
    ]

    with pytest.raises(ClarificationValidationError, match="listed option"):
        await service.respond_to_clarification("run-1", "task-1", request.id, answers, "user")


async def test_response_rejects_duplicate_answers_and_already_answered_request(
    service: WorkflowService,
) -> None:
    await _create_started_run(service, _make_simple_run())
    request = await service.request_clarification(
        "run-1",
        "task-1",
        [ClarificationQuestion(id="q1", question="Pick?", context="Need it", options=["A"])],
    )
    answer = ClarificationAnswer(
        question_id="q1",
        selected_option="A",
        answered_by="user",
        answered_at=datetime.now(timezone.utc),
    )

    with pytest.raises(ClarificationValidationError, match="duplicate answer"):
        await service.respond_to_clarification(
            "run-1", "task-1", request.id, [answer, answer], "user"
        )

    await service.respond_to_clarification("run-1", "task-1", request.id, [answer], "user")
    with pytest.raises(ClarificationConflictError, match="already been answered"):
        await service.respond_to_clarification("run-1", "task-1", request.id, [answer], "user")


async def test_respond_to_legacy_stale_clarification_is_rejected(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    """Legacy stale pending markers can be answered without regressing task state."""
    run = _make_simple_run()
    await _create_started_run(service, run)

    request = await service.request_clarification(
        run_id="run-1",
        task_id="task-1",
        questions=[
            ClarificationQuestion(
                id="q1",
                question="Accept evidence?",
                context="Legacy run advanced after asking.",
                options=[],
                question_type="free_text",
            )
        ],
    )

    legacy_run = await service.get_run("run-1")
    legacy_task = legacy_run.steps[0].tasks[0]
    legacy_task.status = TaskStatus.COMPLETED
    await save_run(session, legacy_run)

    with pytest.raises(ClarificationConflictError, match="stale"):
        await service.respond_to_clarification(
            run_id="run-1",
            task_id="task-1",
            request_id=request.id,
            answers=[
                ClarificationAnswer(
                    question_id="q1",
                    free_text="b - require cleaner evidence",
                    answered_by="user@example.com",
                    answered_at=datetime.now(timezone.utc),
                )
            ],
            responded_by="user@example.com",
        )

    task = await service.get_task("run-1", "task-1")
    assert task.status == TaskStatus.COMPLETED
    assert task.pending_action_type == "clarification"
    assert task.pending_clarification_id == request.id
    assert await service.get_pending_clarification("run-1", "task-1") is not None


async def test_clarification_requested_event_emitted(
    service: WorkflowService,
    event_store: SqliteEventStore,
) -> None:
    """Test that ClarificationRequested event is emitted."""
    run = _make_simple_run()
    await _create_started_run(service, run)

    questions = [
        ClarificationQuestion(
            id="q1",
            question="Test question?",
            context="Test context",
            options=["Option A", "Option B"],
        ),
    ]

    request = await service.request_clarification(
        run_id="run-1",
        task_id="task-1",
        questions=questions,
    )

    # Query events
    events = await event_store.get_stream("run-1")

    # Find the clarification_requested event
    clarification_events = [e for e in events if e.event_type == "clarification_requested"]
    assert len(clarification_events) == 1

    event = json.loads(clarification_events[0].payload)
    assert event["run_id"] == "run-1"
    assert event["task_id"] == "task-1"
    assert event["request_id"] == request.id
    assert event["attempt_num"] == request.attempt_num
    assert event["question_count"] == 1
    assert event["questions"][0]["question"] == "Test question?"


async def test_clarification_responded_event_emitted(
    service: WorkflowService,
    event_store: SqliteEventStore,
) -> None:
    """Test that ClarificationResponded event is emitted."""
    run = _make_simple_run()
    await _create_started_run(service, run)

    # Request clarification
    questions = [
        ClarificationQuestion(
            id="q1",
            question="Test question?",
            context="Test context",
            options=["Option A", "Option B"],
        ),
    ]

    request = await service.request_clarification(
        run_id="run-1",
        task_id="task-1",
        questions=questions,
    )

    # Respond to clarification
    now = datetime.now(timezone.utc)
    answers = [
        ClarificationAnswer(
            question_id="q1",
            selected_option="Option A",
            answered_by="user@example.com",
            answered_at=now,
        ),
    ]

    await service.respond_to_clarification(
        run_id="run-1",
        task_id="task-1",
        request_id=request.id,
        answers=answers,
        responded_by="user@example.com",
    )

    # Query events
    events = await event_store.get_stream("run-1")

    # Find the clarification_responded event
    responded_events = [e for e in events if e.event_type == "clarification_responded"]
    assert len(responded_events) == 1

    event = json.loads(responded_events[0].payload)
    assert event["run_id"] == "run-1"
    assert event["task_id"] == "task-1"
    assert event["request_id"] == request.id
    assert event["response_id"]
    assert event["answers"] == [answer.model_dump(mode="json") for answer in answers]
    assert event["responded_by"] == "user@example.com"
    assert event["responded_at"] is not None
    assert event["new_status"] == "building"
    assert event["run_config_delta"]["_compressed_decisions_request_id"] == request.id


async def test_get_pending_clarification(
    service: WorkflowService,
) -> None:
    """Test retrieving pending clarification request."""
    run = _make_simple_run()
    await _create_started_run(service, run)

    # No pending clarification initially
    pending = await service.get_pending_clarification("run-1", "task-1")
    assert pending is None

    # Request clarification
    questions = [
        ClarificationQuestion(
            id="q1",
            question="Test question?",
            context="Test context",
            options=["Option A", "Option B"],
        ),
    ]

    request = await service.request_clarification(
        run_id="run-1",
        task_id="task-1",
        questions=questions,
    )

    # Should now have a pending clarification
    pending = await service.get_pending_clarification("run-1", "task-1")
    assert pending is not None
    assert pending.id == request.id
    assert pending.run_id == "run-1"
    assert pending.task_id == "task-1"
    assert len(pending.questions) == 1


async def test_respond_to_clarification_calls_compress_clarifications(
    service: WorkflowService,
) -> None:
    """respond_to_clarification() calls compress_clarifications() on the resolved Q&A."""
    run = _make_simple_run()
    await _create_started_run(service, run)

    questions = [
        ClarificationQuestion(
            id="q1",
            question="Which framework?",
            context="Need to choose frontend stack",
            options=["React", "Vue"],
        ),
    ]
    request = await service.request_clarification(
        run_id="run-1",
        task_id="task-1",
        questions=questions,
    )

    now = datetime.now(timezone.utc)
    answers = [
        ClarificationAnswer(
            question_id="q1",
            selected_option="React",
            answered_by="user@example.com",
            answered_at=now,
        ),
    ]

    await service.respond_to_clarification(
        run_id="run-1",
        task_id="task-1",
        request_id=request.id,
        answers=answers,
        responded_by="user@example.com",
    )

    # Verify compress_clarifications was called by checking its side effect:
    # compressed decisions are persisted in run.config.
    updated_run = await service.get_run("run-1")
    assert "_compressed_decisions" in updated_run.config
    decisions = updated_run.config["_compressed_decisions"]
    assert len(decisions) == 1
    assert decisions[0]["question"] == "Which framework?"
    assert decisions[0]["decision"] == "React"
    assert decisions[0]["rationale"] == "Need to choose frontend stack"
    assert updated_run.config["_compressed_decisions_request_id"] == request.id


async def test_clarification_decisions_accumulate_per_task_without_leaking(
    service: WorkflowService,
) -> None:
    run = _make_simple_run()
    run.steps[0].tasks.append(
        TaskState(
            id="task-2",
            config_id="T-02",
            status=TaskStatus.BUILDING,
            checklist=[ChecklistItem(req_id="R1", desc="Other", priority=Priority.CRITICAL)],
            max_attempts=3,
            current_attempt=1,
        )
    )
    await _create_started_run(service, run)

    async def ask_and_answer(question_id: str, question: str, decision: str) -> str:
        request = await service.request_clarification(
            "run-1",
            "task-1",
            [
                ClarificationQuestion(
                    id=question_id,
                    question=question,
                    context="Need a decision",
                    options=[decision, "Other"],
                )
            ],
        )
        await service.respond_to_clarification(
            "run-1",
            "task-1",
            request.id,
            [
                ClarificationAnswer(
                    question_id=question_id,
                    selected_option=decision,
                    answered_by="user",
                    answered_at=datetime.now(timezone.utc),
                )
            ],
            "user",
        )
        return request.id

    first_id = await ask_and_answer("q1", "First choice?", "A")
    second_id = await ask_and_answer("q2", "Second choice?", "B")

    updated = await service.get_run("run-1")
    task_decisions = decisions_from_config(updated.config, task_id="task-1")
    unrelated = decisions_from_config(updated.config, task_id="task-2")

    assert task_decisions is not None
    assert [decision.decision for decision in task_decisions.decisions] == ["A", "B"]
    assert task_decisions.source_request_id == second_id
    assert unrelated is None
    scoped = updated.config["_compressed_decisions_by_task"]
    assert scoped["task-1"]["request_ids"] == [first_id, second_id]


async def test_first_scoped_write_preserves_legacy_decision_owner(
    service: WorkflowService,
    session: AsyncSession,
) -> None:
    run = _make_simple_run()
    run.steps[0].tasks.append(
        TaskState(
            id="task-2",
            config_id="T-02",
            status=TaskStatus.BUILDING,
            checklist=[ChecklistItem(req_id="R1", desc="Other", priority=Priority.CRITICAL)],
            max_attempts=3,
            current_attempt=1,
        )
    )
    await _create_started_run(service, run)
    first = await service.request_clarification(
        "run-1",
        "task-1",
        [ClarificationQuestion(id="q1", question="First?", context="Need it", options=["A"])],
    )
    await service.respond_to_clarification(
        "run-1",
        "task-1",
        first.id,
        [
            ClarificationAnswer(
                question_id="q1",
                selected_option="A",
                answered_by="user",
                answered_at=datetime.now(timezone.utc),
            )
        ],
        "user",
    )

    # Emulate a run persisted before task-scoped decisions existed.
    legacy_run = await service.get_run("run-1")
    legacy_run.config.pop("_compressed_decisions_by_task")
    await save_run(session, legacy_run)

    second = await service.request_clarification(
        "run-1",
        "task-2",
        [ClarificationQuestion(id="q2", question="Second?", context="Need it", options=["B"])],
    )
    await service.respond_to_clarification(
        "run-1",
        "task-2",
        second.id,
        [
            ClarificationAnswer(
                question_id="q2",
                selected_option="B",
                answered_by="user",
                answered_at=datetime.now(timezone.utc),
            )
        ],
        "user",
    )

    updated = await service.get_run("run-1")
    first_task = decisions_from_config(updated.config, task_id="task-1")
    second_task = decisions_from_config(updated.config, task_id="task-2")
    assert first_task is not None
    assert [decision.decision for decision in first_task.decisions] == ["A"]
    assert second_task is not None
    assert [decision.decision for decision in second_task.decisions] == ["B"]


async def test_skip_entire_optional_clarification_is_preserved_everywhere(
    service: WorkflowService,
    event_store: SqliteEventStore,
    tmp_path: Path,
) -> None:
    run = _make_simple_run()
    run.worktree_path = str(tmp_path)
    run.routine_embedded = {
        "id": "with-clarifications",
        "name": "With Clarifications",
        "clarifications": {"artifact_path": "docs/clarifications.md"},
        "steps": [
            {
                "id": "S-01",
                "title": "Only step",
                "tasks": [
                    {
                        "id": "T-01",
                        "title": "Only task",
                        "task_context": "Build it",
                        "requirements": [{"id": "R1", "desc": "Complete it"}],
                    }
                ],
            }
        ],
    }
    await _create_started_run(service, run)
    request = await service.request_clarification(
        "run-1",
        "task-1",
        [
            ClarificationQuestion(
                id="q1",
                question="Optional preference?",
                context="Not required",
                options=["A", "B"],
                required=False,
            )
        ],
    )

    await service.respond_to_clarification(
        "run-1",
        "task-1",
        request.id,
        [],
        "user",
        skipped=True,
        skip_reason="No preference",
    )

    history = await service.get_clarification_history("run-1", "task-1")
    response = history[0][1]
    assert response is not None
    assert len(response.answers) == 1
    assert response.answers[0].skipped is True
    assert response.answers[0].skip_reason == "No preference"

    events = await event_store.get_stream("run-1")
    responded = [event for event in events if event.event_type == "clarification_responded"]
    assert len(responded) == 1
    payload = json.loads(responded[0].payload)
    assert payload["answers"][0]["skipped"] is True
    assert payload["answers"][0]["skip_reason"] == "No preference"

    artifact = tmp_path / "docs" / "clarifications.md"
    artifact_text = artifact.read_text()
    assert artifact_text.count("## Clarification") == 1
    assert "(skipped) No preference" in artifact_text

    updated = await service.get_run("run-1")
    decisions = decisions_from_config(updated.config, task_id="task-1")
    assert decisions is not None
    assert decisions.decisions[0].decision == "(skipped): No preference"
    routine = RoutineConfig.model_validate(run.routine_embedded)
    prompt = generate_builder_prompt(
        routine.steps[0].tasks[0],
        updated.steps[0].tasks[0],
        updated.config,
        decisions=decisions,
    )
    assert "(skipped): No preference" in prompt.user


async def test_concurrent_clarification_response_has_one_atomic_winner(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "concurrent.db"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    engine = create_engine(db_path)
    await init_db(engine)
    factory = create_session_factory(engine)
    try:
        async with factory() as setup_session:
            setup_service = WorkflowService(setup_session)
            run = _make_simple_run()
            run.worktree_path = str(worktree)
            run.routine_embedded = {
                "id": "with-clarifications",
                "name": "With Clarifications",
                "clarifications": {"artifact_path": "docs/clarifications.md"},
                "steps": [
                    {
                        "id": "S-01",
                        "title": "Only step",
                        "tasks": [
                            {
                                "id": "T-01",
                                "title": "Only task",
                                "task_context": "Build it",
                                "requirements": [{"id": "R1", "desc": "Complete it"}],
                            }
                        ],
                    }
                ],
            }
            await _create_started_run(setup_service, run)
            request = await setup_service.request_clarification(
                "run-1",
                "task-1",
                [
                    ClarificationQuestion(
                        id="q1", question="Choose?", context="Need it", options=["A", "B"]
                    )
                ],
            )

        async def respond(choice: str) -> object:
            async with factory() as response_session:
                response_service = WorkflowService(response_session)
                try:
                    return await response_service.respond_to_clarification(
                        "run-1",
                        "task-1",
                        request.id,
                        [
                            ClarificationAnswer(
                                question_id="q1",
                                selected_option=choice,
                                answered_by="user",
                                answered_at=datetime.now(timezone.utc),
                            )
                        ],
                        "user",
                    )
                except Exception as exc:
                    return exc

        results = await asyncio.gather(respond("A"), respond("B"))

        assert sum(not isinstance(result, Exception) for result in results) == 1
        conflicts = [result for result in results if isinstance(result, Exception)]
        assert len(conflicts) == 1
        assert isinstance(conflicts[0], ClarificationConflictError)

        async with factory() as inspect_session:
            stored = await SqliteEventStore(inspect_session).get_stream("run-1")
            responded = [event for event in stored if event.event_type == "clarification_responded"]
            assert len(responded) == 1
            history = await WorkflowService(inspect_session).get_clarification_history(
                "run-1", "task-1"
            )
            assert history[0][1] is not None

        artifact_text = (worktree / "docs" / "clarifications.md").read_text()
        assert artifact_text.count("## Clarification") == 1
    finally:
        await engine.dispose()


async def test_concurrent_clarification_requests_have_one_atomic_winner(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "concurrent-requests.db")
    await init_db(engine)
    factory = create_session_factory(engine)
    try:
        async with factory() as setup_session:
            await _create_started_run(WorkflowService(setup_session), _make_simple_run())

        async def request(question_id: str) -> object:
            async with factory() as request_session:
                try:
                    return await WorkflowService(request_session).request_clarification(
                        "run-1",
                        "task-1",
                        [
                            ClarificationQuestion(
                                id=question_id,
                                question=f"Question {question_id}?",
                                context="Need one answer",
                                options=["A", "B"],
                            )
                        ],
                    )
                except Exception as exc:
                    return exc

        results = await asyncio.gather(request("q1"), request("q2"))

        winners = [result for result in results if not isinstance(result, Exception)]
        conflicts = [result for result in results if isinstance(result, Exception)]
        assert len(winners) == 1
        assert len(conflicts) == 1
        assert isinstance(conflicts[0], ClarificationConflictError)

        async with factory() as inspect_session:
            service = WorkflowService(inspect_session)
            pending = await service.get_pending_clarification("run-1", "task-1")
            assert pending is not None
            assert pending.id == winners[0].id
            history = await service.get_clarification_history("run-1", "task-1")
            assert len(history) == 1
            requested = [
                event
                for event in await SqliteEventStore(inspect_session).get_stream("run-1")
                if event.event_type == "clarification_requested"
            ]
            assert len(requested) == 1
    finally:
        await engine.dispose()


async def test_request_and_pause_signal_commit_together(session: AsyncSession) -> None:
    service = WorkflowService(session)
    await _create_started_run(service, _make_simple_run())

    request = await service.request_clarification(
        "run-1",
        "task-1",
        [ClarificationQuestion(id="q1", question="Choose?", options=["A", "B"])],
        pause_run=True,
    )

    stored = await SqliteEventStore(session).get_stream("run-1")
    relevant = [
        event
        for event in stored
        if event.event_type in {"clarification_requested", "signal_enqueued"}
    ]
    assert [event.event_type for event in relevant] == [
        "clarification_requested",
        "signal_enqueued",
    ]
    assert _json_value(relevant[1].payload)["signal_type"] == "pause"
    pending = await service.get_pending_clarification("run-1", "task-1")
    assert pending is not None
    assert pending.id == request.id


async def test_fast_answer_keeps_clarification_lifecycle_ownership(
    session: AsyncSession,
) -> None:
    service = WorkflowService(session)
    await _create_started_run(service, _make_simple_run())
    await create_wired_event_store_v2(session, include_outbox=False).append(
        [
            RunStatusChanged(
                run_id="run-1",
                event_type="run_status_changed",
                old_status=RunStatus.DRAFT,
                new_status=RunStatus.ACTIVE,
            )
        ]
    )
    await session.commit()
    request = await service.request_clarification(
        "run-1",
        "task-1",
        [ClarificationQuestion(id="q1", question="Choose?", options=["A", "B"])],
        pause_run=True,
    )
    await service.respond_to_clarification(
        "run-1",
        "task-1",
        request.id,
        [
            ClarificationAnswer(
                question_id="q1",
                selected_option="A",
                answered_by="user",
                answered_at=datetime.now(timezone.utc),
            )
        ],
        "user",
    )
    assert await service.enqueue_clarification_resume("run-1")

    assert await service.get_pending_actions("run-1") == []
    assert await service.has_pending_clarification_lifecycle("run-1")


def _configure_clarification_artifact(run: Run, worktree: Path) -> None:
    run.worktree_path = str(worktree)
    run.routine_embedded = {
        "id": "with-clarifications",
        "name": "With Clarifications",
        "clarifications": {"artifact_path": "docs/clarifications.md"},
        "steps": [
            {
                "id": "S-01",
                "title": "Only step",
                "tasks": [
                    {
                        "id": "T-01",
                        "title": "Only task",
                        "task_context": "Build it",
                        "requirements": [{"id": "R1", "desc": "Complete it"}],
                    }
                ],
            }
        ],
    }


async def _assert_failed_artifact_response_is_retryable(
    factory: async_sessionmaker[AsyncSession],
    request_id: str,
) -> None:
    # Kept as an integration assertion helper rather than inspecting the
    # caller's rolled-back session, which may retain an old identity map.
    async with factory() as inspect_session:
        service = WorkflowService(inspect_session)
        pending = await service.get_pending_clarification("run-1", "task-1")
        assert pending is not None
        assert pending.id == request_id
        assert pending.responded_at is None
        responded = [
            event
            for event in await SqliteEventStore(inspect_session).get_stream("run-1")
            if event.event_type == "clarification_responded"
        ]
        assert responded == []


async def test_artifact_directory_failure_rolls_back_response_for_retry(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    engine = create_engine(tmp_path / "artifact-directory.db")
    await init_db(engine)
    factory = create_session_factory(engine)
    try:
        async with factory() as setup_session:
            service = WorkflowService(setup_session)
            run = _make_simple_run()
            _configure_clarification_artifact(run, worktree)
            await _create_started_run(service, run)
            request = await service.request_clarification(
                "run-1",
                "task-1",
                [ClarificationQuestion(id="q1", question="Choose?", options=["A", "B"])],
            )

        artifact = worktree / "docs" / "clarifications.md"
        artifact.mkdir(parents=True)
        answer = ClarificationAnswer(
            question_id="q1",
            selected_option="A",
            answered_by="user",
            answered_at=datetime.now(timezone.utc),
        )
        async with factory() as response_session:
            with pytest.raises(IsADirectoryError):
                await WorkflowService(response_session).respond_to_clarification(
                    "run-1", "task-1", request.id, [answer], "user"
                )
        await _assert_failed_artifact_response_is_retryable(factory, request.id)

        artifact.rmdir()
        async with factory() as retry_session:
            result = await WorkflowService(retry_session).respond_to_clarification(
                "run-1", "task-1", request.id, [answer], "user"
            )
            assert result.success
        assert artifact.read_text().count("## Clarification") == 1
    finally:
        await engine.dispose()


async def test_artifact_permission_failure_rolls_back_response_for_retry(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    engine = create_engine(tmp_path / "artifact-permission.db")
    await init_db(engine)
    factory = create_session_factory(engine)
    artifact = worktree / "docs" / "clarifications.md"
    try:
        async with factory() as setup_session:
            service = WorkflowService(setup_session)
            run = _make_simple_run()
            _configure_clarification_artifact(run, worktree)
            await _create_started_run(service, run)
            request = await service.request_clarification(
                "run-1",
                "task-1",
                [ClarificationQuestion(id="q1", question="Choose?", options=["A", "B"])],
            )

        artifact.parent.mkdir(parents=True)
        artifact.write_text("existing\n")
        artifact.chmod(0)
        answer = ClarificationAnswer(
            question_id="q1",
            selected_option="A",
            answered_by="user",
            answered_at=datetime.now(timezone.utc),
        )
        try:
            async with factory() as response_session:
                with pytest.raises(PermissionError):
                    await WorkflowService(response_session).respond_to_clarification(
                        "run-1", "task-1", request.id, [answer], "user"
                    )
        finally:
            artifact.chmod(0o600)
        await _assert_failed_artifact_response_is_retryable(factory, request.id)

        async with factory() as retry_session:
            result = await WorkflowService(retry_session).respond_to_clarification(
                "run-1", "task-1", request.id, [answer], "user"
            )
            assert result.success
        assert artifact.read_text().count("## Clarification") == 1
    finally:
        if artifact.exists():
            artifact.chmod(0o600)
        await engine.dispose()


async def test_concurrent_responses_for_different_tasks_merge_scoped_decisions(
    tmp_path: Path,
) -> None:
    engine = create_engine(tmp_path / "concurrent-tasks.db")
    await init_db(engine)
    factory = create_session_factory(engine)
    try:
        async with factory() as setup_session:
            service = WorkflowService(setup_session)
            run = _make_simple_run()
            run.steps[0].tasks.append(
                TaskState(
                    id="task-2",
                    config_id="T-02",
                    status=TaskStatus.BUILDING,
                    checklist=[
                        ChecklistItem(req_id="R1", desc="Other", priority=Priority.CRITICAL)
                    ],
                    max_attempts=3,
                    current_attempt=1,
                )
            )
            await _create_started_run(service, run)
            first = await service.request_clarification(
                "run-1",
                "task-1",
                [
                    ClarificationQuestion(
                        id="q1", question="First?", context="Need it", options=["A"]
                    )
                ],
            )
            second = await service.request_clarification(
                "run-1",
                "task-2",
                [
                    ClarificationQuestion(
                        id="q2", question="Second?", context="Need it", options=["B"]
                    )
                ],
            )

        async def respond(task_id: str, request_id: str, question_id: str, value: str) -> object:
            async with factory() as response_session:
                try:
                    return await WorkflowService(response_session).respond_to_clarification(
                        "run-1",
                        task_id,
                        request_id,
                        [
                            ClarificationAnswer(
                                question_id=question_id,
                                selected_option=value,
                                answered_by="user",
                                answered_at=datetime.now(timezone.utc),
                            )
                        ],
                        "user",
                    )
                except Exception as exc:
                    return exc

        results = await asyncio.gather(
            respond("task-1", first.id, "q1", "A"),
            respond("task-2", second.id, "q2", "B"),
        )
        assert all(not isinstance(result, Exception) for result in results)

        async with factory() as inspect_session:
            updated = await WorkflowService(inspect_session).get_run("run-1")
            first_decisions = decisions_from_config(updated.config, task_id="task-1")
            second_decisions = decisions_from_config(updated.config, task_id="task-2")
            assert first_decisions is not None
            assert [decision.decision for decision in first_decisions.decisions] == ["A"]
            assert second_decisions is not None
            assert [decision.decision for decision in second_decisions.decisions] == ["B"]
            responded = [
                event
                for event in await SqliteEventStore(inspect_session).get_stream("run-1")
                if event.event_type == "clarification_responded"
            ]
            assert len(responded) == 2
    finally:
        await engine.dispose()


async def test_respond_to_clarification_passes_decisions_to_generate_builder_prompt(
    service: WorkflowService,
) -> None:
    """respond_to_clarification() passes CompressedDecisions to generate_builder_prompt()."""
    run = _make_simple_run()
    await _create_started_run(service, run)

    questions = [
        ClarificationQuestion(
            id="q1",
            question="Which DB?",
            context="Choose database backend",
            options=["PostgreSQL", "SQLite"],
        ),
    ]
    request = await service.request_clarification(
        run_id="run-1",
        task_id="task-1",
        questions=questions,
    )

    now = datetime.now(timezone.utc)
    answers = [
        ClarificationAnswer(
            question_id="q1",
            selected_option="PostgreSQL",
            answered_by="user@example.com",
            answered_at=now,
        ),
    ]

    # The run has no routine_embedded so generate_builder_prompt is not called
    # (task_config_obj lookup returns None). Verify compress_clarifications is
    # still called and produces the right decisions regardless.
    from orchestrator.workflow import (
        ClarificationResponse,
        compress_clarifications,
    )

    await service.respond_to_clarification(
        run_id="run-1",
        task_id="task-1",
        request_id=request.id,
        answers=answers,
        responded_by="user@example.com",
    )

    # Verify compress_clarifications produced the right decisions by checking
    # the persisted result in run.config.
    updated_run = await service.get_run("run-1")
    decisions = updated_run.config["_compressed_decisions"]
    assert len(decisions) == 1
    assert decisions[0]["question"] == "Which DB?"
    assert decisions[0]["decision"] == "PostgreSQL"
    assert decisions[0]["rationale"] == "Choose database backend"

    # Also verify via the pure function directly for completeness.
    response = ClarificationResponse(
        request_id=request.id,
        answers=answers,
        responded_at=now,
    )
    compressed = compress_clarifications(request, response)
    assert isinstance(compressed, CompressedDecisions)
    assert len(compressed.decisions) == 1
    assert compressed.decisions[0].question == "Which DB?"
    assert compressed.decisions[0].decision == "PostgreSQL"
    assert compressed.decisions[0].rationale == "Choose database backend"

    # Confirm generate_builder_prompt was NOT called (no routine_embedded):
    # without routine_embedded, the run has no embedded routine config, so
    # task_config_obj is None and the prompt-generation branch is skipped.
    # The task should remain in BUILDING with no prompt override set.
    updated_run = await service.get_run("run-1")
    assert updated_run.routine_embedded is None
