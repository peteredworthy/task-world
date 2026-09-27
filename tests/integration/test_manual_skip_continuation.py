"""Product-boundary acceptance for manual-gate physical continuation."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.sql.dml import Update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from orchestrator.api import create_app
from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    ProjectionRegistry,
    RunRepository,
    RunStateProjector,
    SqliteEventStore,
    TaskStateProjector,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
    save_run,
)
from orchestrator.envfiles import (
    EnvFileLifecycle,
    EnvFileStore,
    SnapshotManifest,
    SnapshotPointType,
)
from orchestrator.workflow import (
    RunWorkflow,
    RunStatusChanged,
    RunStepBackward,
    SkipManualGateCommand,
    SignalConsumer,
    SignalEnqueued,
    StepSkipped,
    WorkflowService,
    deserialize_event,
    handle_skip_manual_gate,
)
from orchestrator.workflow import InvalidTransitionError


async def _service(session: AsyncSession) -> WorkflowService:
    return WorkflowService(session)


def _manual_routine(*, with_work: bool = False) -> dict[str, object]:
    steps: list[dict[str, object]] = [
        {
            "id": "gate",
            "title": "Gate",
            "condition": {"when": "manual"},
            "tasks": [{"id": "waived", "title": "Waived"}],
        }
    ]
    if with_work:
        steps.append(
            {
                "id": "work",
                "title": "Work",
                "tasks": [{"id": "task", "title": "Task"}],
            }
        )
    return {"id": "manual-product-proof", "name": "Manual product proof", "steps": steps}


async def _create_paused_manual_run(
    client: AsyncClient, app: object, *, with_work: bool = False
) -> tuple[str, str]:
    created = await client.post(
        "/api/runs",
        json={
            "execution_mode": "legacy",
            "agent_runner_type": "cli_subprocess",
            "repo_name": "disposable",
            "branch": "main",
            "worktree_enabled": False,
            "routine_embedded": _manual_routine(with_work=with_work),
        },
    )
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    step_id = created.json()["steps"][0]["id"]
    assert (await client.post(f"/api/runs/{run_id}/start")).status_code == 202
    await SignalConsumer(app.state.session_factory, _service)._process_run(run_id)  # type: ignore[attr-defined]
    paused = (await client.get(f"/api/runs/{run_id}")).json()
    assert (paused["status"], paused["pause_reason"]) == ("paused", "manual_gate")
    return run_id, step_id


@pytest.mark.asyncio
async def test_rest_manual_skip_rearms_once_without_second_lifecycle_transition(
    tmp_path: Path,
) -> None:
    app = create_app(db_path=str(tmp_path / "manual-skip.db"))
    await init_db(app.state.engine)
    routine = {
        "id": "manual-then-work",
        "name": "manual-then-work",
        "steps": [
            {
                "id": "gate",
                "title": "Gate",
                "condition": {"when": "manual"},
                "tasks": [{"id": "waived", "title": "Waived"}],
            },
            {
                "id": "work",
                "title": "Work",
                "tasks": [{"id": "task", "title": "Task"}],
            },
        ],
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/api/runs",
                json={
                    "execution_mode": "legacy",
                    "agent_runner_type": "cli_subprocess",
                    "repo_name": "disposable",
                    "branch": "main",
                    "worktree_enabled": False,
                    "routine_embedded": routine,
                },
            )
            assert created.status_code == 201
            run_id = created.json()["id"]
            step_id = created.json()["steps"][0]["id"]
            assert (await client.post(f"/api/runs/{run_id}/start")).status_code == 202
            await SignalConsumer(app.state.session_factory, _service)._process_run(run_id)
            paused = (await client.get(f"/api/runs/{run_id}")).json()
            assert (paused["status"], paused["pause_reason"]) == ("paused", "manual_gate")

            skipped = await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            assert skipped.status_code == 200
            assert skipped.json()["status"] == "active"

            observed: list[str] = []

            async def observe(workflow: RunWorkflow) -> None:
                observed.append(workflow.run_id)

            restarted = SignalConsumer(
                app.state.session_factory,
                _service,
                workflow_runner=observe,
            )
            await restarted._process_run(run_id)
            await asyncio.sleep(0)
            duplicate_after_restart = SignalConsumer(
                app.state.session_factory,
                _service,
                workflow_runner=observe,
            )
            await duplicate_after_restart._process_run(run_id)
            await asyncio.sleep(0)
            assert observed == [run_id]

            async with app.state.session_factory() as session:
                stored = await SqliteEventStore(session).get_stream(run_id)
            event_types = [event.event_type for event in stored]
            assert event_types.count("step_skipped") == 1
            active_transitions = [
                event
                for event in stored
                if event.event_type == "run_status_changed"
                and '"new_status":"active"' in event.payload.replace(" ", "")
            ]
            assert len(active_transitions) == 2  # start and accepted skip; delivery adds none
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_old_manual_skip_episode_cannot_rearm_same_projected_gate_and_index(
    tmp_path: Path,
) -> None:
    """A newer accepted episode fences an old queued signal despite equal row state."""
    app = create_app(db_path=str(tmp_path / "stale-manual-skip.db"))
    await init_db(app.state.engine)
    routine = {
        "id": "repeat-gate-shape",
        "name": "repeat-gate-shape",
        "steps": [
            {
                "id": "gate",
                "title": "Gate",
                "condition": {"when": "manual"},
                "tasks": [{"id": "waived", "title": "Waived"}],
            },
            {
                "id": "work",
                "title": "Work",
                "tasks": [{"id": "task", "title": "Task"}],
            },
        ],
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/api/runs",
                json={
                    "execution_mode": "legacy",
                    "agent_runner_type": "cli_subprocess",
                    "repo_name": "disposable",
                    "branch": "main",
                    "worktree_enabled": False,
                    "routine_embedded": routine,
                },
            )
            run_id = created.json()["id"]
            step_id = created.json()["steps"][0]["id"]
            assert (await client.post(f"/api/runs/{run_id}/start")).status_code == 202
            await SignalConsumer(app.state.session_factory, _service)._process_run(run_id)
            assert (
                await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            ).status_code == 200

        async with app.state.session_factory() as session:
            store = SqliteEventStore(session)
            stored = await store.get_stream(run_id)
            queued = [
                deserialize_event(event.event_type, event.payload)
                for event in stored
                if event.event_type == "signal_enqueued"
            ]
            resume = [
                event
                for event in queued
                if isinstance(event, SignalEnqueued)
                and event.signal_type == "resume"
                and (event.payload or {}).get("source") == "manual_skip"
            ]
            assert len(resume) == 1
            old_identity = resume[0].payload
            assert old_identity is not None
            assert old_identity["accepted_progression_id"]

            # This accepted fact represents the later episode after control has
            # returned to the same gate/index. Its projection is intentionally
            # indistinguishable from the old episode; only durable identity differs.
            await store.append(
                StepSkipped(
                    run_id=run_id,
                    step_index=0,
                    step_id=step_id,
                    skip_reason="manual_skip",
                    completed=True,
                    current_step_index_after=1,
                    accepted_progression_id="newer-accepted-episode",
                )
            )
            await session.commit()
            lifecycle_count_before = sum(
                event.event_type == "run_status_changed" for event in await store.get_stream(run_id)
            )

        observed: list[str] = []

        async def observe(workflow: RunWorkflow) -> None:
            observed.append(workflow.run_id)

        restarted = SignalConsumer(
            app.state.session_factory,
            _service,
            workflow_runner=observe,
        )
        await restarted._process_run(run_id)
        await asyncio.sleep(0)
        assert observed == []

        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
        assert (
            sum(event.event_type == "run_status_changed" for event in stored)
            == lifecycle_count_before
        )
        assert sum(event.event_type == "signal_processed" for event in stored) == 2
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_revisited_manual_gate_identity_is_unique_at_identical_time(
    tmp_path: Path,
) -> None:
    """Two accepted visits never rely on clock uniqueness for continuation identity."""
    app = create_app(db_path=str(tmp_path / "same-time-manual-skip.db"))
    await init_db(app.state.engine)
    accepted_at = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            run_id, step_id = await _create_paused_manual_run(client, app, with_work=True)

        async with app.state.session_factory() as first_session:
            first = await handle_skip_manual_gate(
                SkipManualGateCommand(
                    run_id=run_id,
                    step_id=step_id,
                    timestamp=accepted_at,
                ),
                create_wired_event_store_v2(first_session),
                first_session,
            )
            await WorkflowService(first_session).apply_manual_skip_continuation(first)

        first_identity = first.continuation.identity.accepted_progression_id
        first_position = int(first_identity.removeprefix("event-position:"))
        assert first_identity == f"event-position:{first_position}"
        async with app.state.session_factory() as revisit_session:
            repository = RunRepository(revisit_session)
            after_first = await repository.get(run_id)
            reset_gate = after_first.steps[0].model_copy(
                update={"completed": False, "skipped": False, "skip_reason": None},
                deep=True,
            )
            store = create_wired_event_store_v2(revisit_session)
            await store.append(
                [
                    RunStepBackward(
                        run_id=run_id,
                        from_step_index=1,
                        to_step_index=0,
                        reset_steps=(reset_gate,),
                        timestamp=accepted_at,
                    ),
                    RunStatusChanged(
                        run_id=run_id,
                        old_status="active",
                        new_status="paused",
                        pause_reason="manual_gate",
                        timestamp=accepted_at,
                    ),
                ]
            )
            await revisit_session.commit()

        async with app.state.session_factory() as second_session:
            second = await handle_skip_manual_gate(
                SkipManualGateCommand(
                    run_id=run_id,
                    step_id=step_id,
                    timestamp=accepted_at,
                ),
                create_wired_event_store_v2(second_session),
                second_session,
            )
            await WorkflowService(second_session).apply_manual_skip_continuation(second)

        second_identity = second.continuation.identity.accepted_progression_id
        second_position = int(second_identity.removeprefix("event-position:"))
        assert second_identity == f"event-position:{second_position}"
        assert first_position < second_position

        observed: list[str] = []

        async def observe(workflow: RunWorkflow) -> None:
            observed.append(workflow.run_id)

        restarted = SignalConsumer(
            app.state.session_factory,
            _service,
            workflow_runner=observe,
        )
        older_signal = await restarted._fetch_next_event_signal(run_id)
        assert older_signal is not None
        assert older_signal[2] is not None
        assert older_signal[2]["accepted_progression_id"] == first_identity
        assert first_position < older_signal[0] < second_position
        assert await restarted._dispatch_event_signal(run_id, older_signal)
        await asyncio.sleep(0)
        assert observed == []
        assert run_id not in restarted._active_workflows

        current_signal = await restarted._fetch_next_event_signal(run_id)
        assert current_signal is not None
        assert current_signal[2] is not None
        assert current_signal[2]["accepted_progression_id"] == second_identity
        assert second_position < current_signal[0]
        assert await restarted._dispatch_event_signal(run_id, current_signal)
        await asyncio.sleep(0)
        assert observed == [run_id]
        assert await restarted._fetch_next_event_signal(run_id) is None

        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
        replayed_skip_identities: list[str] = []
        for stored_event in stored:
            if stored_event.event_type != "step_skipped":
                continue
            replayed = deserialize_event(stored_event.event_type, stored_event.payload)
            if isinstance(replayed, StepSkipped) and replayed.skip_reason == "manual_skip":
                replayed_skip_identities.append(f"event-position:{stored_event.position}")
        assert replayed_skip_identities == [first_identity, second_identity]
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_final_manual_skip_has_one_terminal_effect_and_duplicate_is_noop(
    tmp_path: Path,
) -> None:
    """The REST boundary commits one skip and one identified completion."""
    app = create_app(db_path=str(tmp_path / "final-manual.db"))
    env_store = EnvFileStore(tmp_path / "env-store")
    app.state.envfile_store = env_store
    app.state.env_lifecycle = EnvFileLifecycle(env_store)
    await init_db(app.state.engine)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            run_id, step_id = await _create_paused_manual_run(client, app)
            worktree = tmp_path / "worktree"
            worktree.mkdir()
            (worktree / ".env").write_text("TOKEN=accepted\n", encoding="utf-8")
            manifest = SnapshotManifest.model_validate(
                {
                    "run_id": run_id,
                    "env_file_specs": [{"relative_path": ".env"}],
                }
            )
            env_store.save_manifest(manifest)
            async with app.state.session_factory() as session:
                repository = RunRepository(session)
                run = await repository.get(run_id)
                run.worktree_path = str(worktree)
                run.env_file_specs = manifest.env_file_specs
                await save_run(session, run)
                await session.commit()
            first = await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            first_manifest = env_store.load_manifest(run_id)
            second = await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            assert first.status_code == 200
            assert first.json()["status"] == "completed"
            assert second.status_code == 409

        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
        decoded = [deserialize_event(event.event_type, event.payload) for event in stored]
        completions = [
            event
            for event in decoded
            if event.event_type == "run_status_changed"
            and str(event.new_status) in {"completed", "RunStatus.COMPLETED"}
        ]
        assert sum(event.event_type == "step_skipped" for event in decoded) == 1
        assert len(completions) == 1
        assert completions[0].terminal_effect_id is not None
        terminal_snapshots = [
            point
            for point in first_manifest.snapshots
            if point.point_type == SnapshotPointType.RUN_END
        ]
        assert len(terminal_snapshots) == 1
        assert terminal_snapshots[0].terminal_effect_id == completions[0].terminal_effect_id
        assert first_manifest.pending_terminal_effect_id is None
        assert first_manifest.pending_terminal_effect_episode_key is None
        assert env_store.load_manifest(run_id) == first_manifest
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_two_rest_sessions_racing_same_manual_gate_accept_exactly_once(
    tmp_path: Path,
) -> None:
    """Separate DB sessions cannot both accept the same gate/config/index fact."""
    app = create_app(db_path=str(tmp_path / "manual-race.db"))
    await init_db(app.state.engine)
    try:
        transport = ASGITransport(app=app)
        async with (
            AsyncClient(transport=transport, base_url="http://one") as first_client,
            AsyncClient(transport=transport, base_url="http://two") as second_client,
        ):
            run_id, step_id = await _create_paused_manual_run(first_client, app)
            responses = await asyncio.gather(
                first_client.post(f"/api/runs/{run_id}/steps/{step_id}/skip"),
                second_client.post(f"/api/runs/{run_id}/steps/{step_id}/skip"),
            )
            assert sorted(response.status_code for response in responses) == [200, 409]

        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
        assert sum(event.event_type == "step_skipped" for event in stored) == 1
        assert (
            sum(
                event.event_type == "run_status_changed"
                and '"new_status":"completed"' in event.payload.replace(" ", "")
                for event in stored
            )
            == 1
        )
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_preloaded_session_reloads_pinned_gate_before_skip_reservation(
    tmp_path: Path,
) -> None:
    """A stale ORM identity map cannot authorize a gate changed by another session."""
    app = create_app(db_path=str(tmp_path / "stale-pinned-gate.db"))
    await init_db(app.state.engine)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            run_id, step_id = await _create_paused_manual_run(client, app, with_work=True)

        async with app.state.session_factory() as stale_session:
            stale_repository = RunRepository(stale_session)
            stale = await stale_repository.get(run_id)
            assert stale.routine_embedded["steps"][0]["condition"] == {"when": "manual"}

            async with app.state.session_factory() as mutation_session:
                mutation_repository = RunRepository(mutation_session)
                changed = await mutation_repository.get(run_id)
                embedded = dict(changed.routine_embedded or {})
                steps = [dict(step) for step in embedded["steps"]]
                steps[0]["condition"] = {"when": "false"}
                embedded["steps"] = steps
                changed.routine_embedded = embedded
                await save_run(mutation_session, changed)
                await mutation_session.commit()

            with pytest.raises(InvalidTransitionError):
                await handle_skip_manual_gate(
                    SkipManualGateCommand(
                        run_id=run_id,
                        step_id=step_id,
                        timestamp=datetime.now(UTC),
                    ),
                    create_wired_event_store_v2(stale_session),
                    stale_session,
                )
            await stale_session.rollback()

        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
        assert sum(event.event_type == "step_skipped" for event in stored) == 0
    finally:
        await app.state.engine.dispose()


async def _assert_manual_skip_runner_parity(tmp_path: Path, runner: AgentRunnerType | None) -> None:
    """Readback never advertises a manual skip that POST cannot physically continue."""
    app = create_app(db_path=str(tmp_path / f"runner-{runner}.db"))
    await init_db(app.state.engine)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            run_id, step_id = await _create_paused_manual_run(client, app, with_work=True)
            async with app.state.session_factory() as session:
                repository = RunRepository(session)
                run = await repository.get(run_id)
                run.agent_runner_type = runner
                await save_run(session, run)
                await session.commit()

            async with app.state.session_factory() as session:
                before_events = [
                    (event.event_type, event.payload)
                    for event in await SqliteEventStore(session).get_stream(run_id)
                ]
                before_state = (await WorkflowService(session).get_run(run_id)).model_dump_json()

            before = await client.get(f"/api/runs/{run_id}")
            skipped = await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            assert before.status_code == 200
            assert "skip_manual_gate" not in before.json()["available_actions"]
            assert skipped.status_code == 409

        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
            after_state = (await WorkflowService(session).get_run(run_id)).model_dump_json()
        assert [(event.event_type, event.payload) for event in stored] == before_events
        assert after_state == before_state
        assert sum(event.event_type == "step_skipped" for event in stored) == 0
        assert sum(event.event_type == "signal_enqueued" for event in stored) == 1
        observed: list[str] = []

        async def observe(workflow: RunWorkflow) -> None:
            observed.append(workflow.run_id)

        await SignalConsumer(
            app.state.session_factory, _service, workflow_runner=observe
        )._process_run(run_id)
        assert observed == []
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_manual_skip_get_and_post_agree_when_runner_is_missing(tmp_path: Path) -> None:
    await _assert_manual_skip_runner_parity(tmp_path, None)


@pytest.mark.asyncio
async def test_manual_skip_get_and_post_agree_when_runner_is_retired(tmp_path: Path) -> None:
    await _assert_manual_skip_runner_parity(tmp_path, AgentRunnerType.RETIRED)


@pytest.mark.asyncio
async def test_operator_pause_queued_after_manual_skip_wins_over_rearm(tmp_path: Path) -> None:
    """A newer operator pause remains authoritative when queued signals drain."""
    app = create_app(db_path=str(tmp_path / "operator-pause.db"))
    await init_db(app.state.engine)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            run_id, step_id = await _create_paused_manual_run(client, app, with_work=True)
            assert (
                await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            ).status_code == 200
            assert (await client.post(f"/api/runs/{run_id}/pause")).status_code == 202
            consumer = SignalConsumer(app.state.session_factory, _service)
            await consumer._process_run(run_id)
            await consumer._process_run(run_id)
            observed = (await client.get(f"/api/runs/{run_id}")).json()
            assert (observed["status"], observed["pause_reason"]) == (
                "paused",
                "manual_pause",
            )
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_manual_skip_replay_ignores_later_artifact_mutation(tmp_path: Path) -> None:
    """Fresh projection rebuild uses accepted events, never current artifact bytes."""
    app = create_app(db_path=str(tmp_path / "artifact-source.db"))
    await init_db(app.state.engine)
    artifact = tmp_path / "decision.txt"
    artifact.write_text("accepted", encoding="utf-8")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            run_id, step_id = await _create_paused_manual_run(client, app)
            completed = await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            assert completed.status_code == 200
        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
        events = [deserialize_event(event.event_type, event.payload) for event in stored]

        artifact.write_text("mutated-after-acceptance", encoding="utf-8")
        replay_engine = create_engine(str(tmp_path / "artifact-replay.db"))
        await init_db(replay_engine)
        try:
            replay_factory = create_session_factory(replay_engine)
            async with replay_factory() as session:
                registry = ProjectionRegistry()
                registry.register(RunStateProjector())
                registry.register(TaskStateProjector())
                await registry.rebuild_all(events, session)
                await session.commit()
                replayed = await WorkflowService(session).get_run(run_id)
                assert replayed.status.value == "completed"
                assert replayed.steps[0].skipped is True
                assert replayed.steps[0].skip_reason == "manual_skip"
        finally:
            await replay_engine.dispose()
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_empty_repeat_then_each_manual_gate_persists_once_and_replays(
    tmp_path: Path,
) -> None:
    app = create_app(db_path=str(tmp_path / "empty-repeat-manual.db"))
    await init_db(app.state.engine)
    routine = {
        "id": "empty-repeat-two-gates",
        "name": "Empty repeat then two gates",
        "steps": [
            {
                "id": "empty",
                "title": "Empty repeat",
                "condition": {"repeat_for": "item in context.items", "when": "manual"},
                "tasks": [{"id": "empty-task", "title": "Never materialized"}],
            },
            {
                "id": "gate-one",
                "title": "Gate one",
                "condition": {"when": "manual"},
                "tasks": [{"id": "waived-one", "title": "Waived one"}],
            },
            {
                "id": "gate-two",
                "title": "Gate two",
                "condition": {"when": "manual"},
                "tasks": [{"id": "waived-two", "title": "Waived two"}],
            },
        ],
    }
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/api/runs",
                json={
                    "execution_mode": "legacy",
                    "agent_runner_type": "cli_subprocess",
                    "repo_name": "disposable",
                    "branch": "main",
                    "worktree_enabled": False,
                    "config": {"items": []},
                    "routine_embedded": routine,
                },
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["id"]
            assert (await client.post(f"/api/runs/{run_id}/start")).status_code == 202
            await SignalConsumer(app.state.session_factory, _service)._process_run(run_id)
            first_view = (await client.get(f"/api/runs/{run_id}")).json()
            assert first_view["current_step_index"] == 1
            first_gate_id = first_view["steps"][1]["id"]
            first = await client.post(f"/api/runs/{run_id}/steps/{first_gate_id}/skip")
            assert (first.json()["status"], first.json()["pause_reason"]) == (
                "paused",
                "manual_gate",
            )
            second_gate_id = first.json()["steps"][2]["id"]
            second = await client.post(f"/api/runs/{run_id}/steps/{second_gate_id}/skip")
            assert (second.json()["status"], second.json()["pause_reason"]) == (
                "completed",
                None,
            )

        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
        events = [deserialize_event(event.event_type, event.payload) for event in stored]
        manual_skips = [
            event
            for event in events
            if isinstance(event, StepSkipped) and event.skip_reason == "manual_skip"
        ]
        assert [event.step_id for event in manual_skips] == [first_gate_id, second_gate_id]

        replay_engine = create_engine(str(tmp_path / "empty-repeat-replay.db"))
        await init_db(replay_engine)
        try:
            async with create_session_factory(replay_engine)() as session:
                registry = ProjectionRegistry()
                registry.register(RunStateProjector())
                registry.register(TaskStateProjector())
                await registry.rebuild_all(events, session)
                await session.commit()
                replayed = await WorkflowService(session).get_run(run_id)
                assert replayed.status.value == "completed"
                assert replayed.current_step_index == 3
                assert [step.skipped for step in replayed.steps] == [True, True, True]
                assert [step.skip_reason for step in replayed.steps] == [
                    "empty list",
                    "manual_skip",
                    "manual_skip",
                ]
        finally:
            await replay_engine.dispose()
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_operator_pause_during_manual_skip_preparation_prevents_rearm(
    tmp_path: Path,
) -> None:
    """A fresh post-preparation read preserves a concurrently accepted pause."""
    app = create_app(db_path=str(tmp_path / "pause-during-preparation.db"))
    await init_db(app.state.engine)
    entered = asyncio.Event()
    release = asyncio.Event()
    observed: list[str] = []

    async def prepare(_run_id: str, _payload: dict[str, object] | None) -> bool:
        entered.set()
        await release.wait()
        return True

    async def observe(workflow: RunWorkflow) -> None:
        observed.append(workflow.run_id)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            run_id, step_id = await _create_paused_manual_run(client, app, with_work=True)
            assert (
                await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            ).status_code == 200
            consumer = SignalConsumer(
                app.state.session_factory,
                _service,
                workflow_preparer=prepare,
                workflow_runner=observe,
            )
            delivery = asyncio.create_task(consumer._process_run(run_id))
            await entered.wait()
            async with app.state.session_factory() as intervention_session:
                intervention = WorkflowService(intervention_session)
                await intervention.apply_stop_run(run_id)
                await intervention.apply_pause_run(run_id, reason="manual_pause")
            release.set()
            await delivery
            await asyncio.sleep(0)
            after = (await client.get(f"/api/runs/{run_id}")).json()
            assert (after["status"], after["pause_reason"]) == ("paused", "manual_pause")
            assert observed == []

        async with app.state.session_factory() as session:
            stored = await SqliteEventStore(session).get_stream(run_id)
        decoded = [deserialize_event(event.event_type, event.payload) for event in stored]
        assert (
            sum(
                event.event_type == "run_status_changed"
                and str(event.new_status) in {"active", "RunStatus.ACTIVE"}
                for event in decoded
            )
            == 2
        )  # initial start and accepted manual skip; preparation adds no resume edge
    finally:
        await app.state.engine.dispose()


@pytest.mark.asyncio
async def test_operator_pause_before_manual_skip_rearm_reservation_prevents_rearm(
    tmp_path: Path,
) -> None:
    """The writer reservation must reload a newer committed operator pause."""
    app = create_app(db_path=str(tmp_path / "pause-after-skip-evidence.db"))
    await init_db(app.state.engine)
    prepared = False
    intervened = False
    observed: list[str] = []
    run_id = ""

    class PauseBeforeReservation(AsyncSession):
        async def execute(self, statement, *args, **kwargs):
            nonlocal intervened
            if prepared and not intervened and isinstance(statement, Update):
                intervened = True
                async with app.state.session_factory() as operator_session:
                    await WorkflowService(operator_session).apply_pause_run(
                        run_id,
                        reason="manual_pause",
                        error_detail="new operator pause",
                    )
            return await super().execute(statement, *args, **kwargs)

    async def prepare(_run_id: str, _payload: dict[str, object] | None) -> bool:
        nonlocal prepared
        prepared = True
        return True

    async def observe(workflow: RunWorkflow) -> None:
        observed.append(workflow.run_id)

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            run_id, step_id = await _create_paused_manual_run(client, app, with_work=True)
            assert (
                await client.post(f"/api/runs/{run_id}/steps/{step_id}/skip")
            ).status_code == 200
            consumer_sessions = async_sessionmaker(
                app.state.engine,
                expire_on_commit=False,
                class_=PauseBeforeReservation,
            )
            consumer = SignalConsumer(
                consumer_sessions,
                _service,
                workflow_preparer=prepare,
                workflow_runner=observe,
            )
            await consumer._process_run(run_id)
            await asyncio.sleep(0)
            after = (await client.get(f"/api/runs/{run_id}")).json()
            assert intervened
            assert (after["status"], after["pause_reason"], after["last_error"]) == (
                "paused",
                "manual_pause",
                "new operator pause",
            )
            assert observed == []
            assert run_id not in consumer._active_workflows
    finally:
        await app.state.engine.dispose()
