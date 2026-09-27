"""Queued legacy resume must retain the accepted pause episode across preparation."""

from pathlib import Path

from orchestrator.config import AgentRunnerType, RoutineConfig, RunStatus, StepConfig, TaskConfig
from orchestrator.db import (
    RunLifecycleProjector,
    RunRepository,
    create_engine,
    create_session_factory,
    create_wired_event_store_v2,
    init_db,
)
from orchestrator.state import create_run_from_routine
from orchestrator.workflow import (
    EventSignalTransport,
    SignalConsumer,
    WorkflowService,
    WorkflowSignal,
)


async def _check_queued_resume_during_preparation(
    tmp_path: Path, same_value_episode: bool, *, historical_tokenless: bool = False
) -> None:
    engine = create_engine(tmp_path / "queued-resume-episode.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    routine = RoutineConfig(
        id="resume-episode",
        name="Resume episode",
        steps=[
            StepConfig(
                id="S-01",
                title="Work",
                tasks=[TaskConfig(id="T-01", title="Task", task_context="Work")],
            )
        ],
    )

    async def create_service(session):
        return WorkflowService(session)

    try:
        async with sessions() as session:
            service = WorkflowService(session)
            run = create_run_from_routine(
                routine=routine, repo_name="resume-episode", source_branch="main"
            )
            run.execution_mode = "legacy"
            run.agent_runner_type = AgentRunnerType.CLI_SUBPROCESS
            await service.create_run(run)
            await session.commit()
            await service.apply_start_run(run.id)
            await session.commit()
            await service.apply_pause_run(
                run.id,
                reason="manual_pause",
                error_detail=None if same_value_episode else "old pause",
            )
            await session.commit()
            if historical_tokenless:
                transport = EventSignalTransport(
                    create_wired_event_store_v2(session), RunLifecycleProjector()
                )
                await transport.enqueue(run.id, WorkflowSignal.RESUME)
                await session.commit()
            else:
                await service.resume_run(
                    run.id,
                    expected_pause_reason="manual_pause" if same_value_episode else None,
                )

        if historical_tokenless:
            async with sessions() as operator_session:
                operator = WorkflowService(operator_session)
                await operator.apply_pause_run(
                    run.id, reason="manual_pause", error_detail="new operator pause"
                )

        async def prepare(_run_id: str, _payload: dict | None) -> bool:
            async with sessions() as operator_session:
                operator = WorkflowService(operator_session)
                if not historical_tokenless:
                    if same_value_episode:
                        await operator.apply_resume_run(run.id)
                    await operator.apply_pause_run(
                        run.id,
                        reason="manual_pause",
                        error_detail=None if same_value_episode else "new operator pause",
                    )
            return True

        consumer = SignalConsumer(sessions, create_service, workflow_preparer=prepare)
        await consumer._process_run(run.id)

        async with sessions() as session:
            persisted = await RunRepository(session).get(run.id)
            assert persisted.status == RunStatus.PAUSED
            assert persisted.pause_reason == "manual_pause"
            assert persisted.last_error == (None if same_value_episode else "new operator pause")
        assert run.id not in consumer._active_workflows
    finally:
        await engine.dispose()


async def test_queued_resume_preserves_newer_operator_diagnostics(tmp_path: Path) -> None:
    await _check_queued_resume_during_preparation(tmp_path, same_value_episode=False)


async def test_queued_resume_rejects_same_value_pause_episode(tmp_path: Path) -> None:
    await _check_queued_resume_during_preparation(tmp_path, same_value_episode=True)


async def test_historical_resume_signal_rejects_new_pause_before_delivery(
    tmp_path: Path,
) -> None:
    await _check_queued_resume_during_preparation(
        tmp_path, same_value_episode=False, historical_tokenless=True
    )
