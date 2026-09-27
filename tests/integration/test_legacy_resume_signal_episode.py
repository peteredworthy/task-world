"""Queued legacy resume must retain the accepted pause episode across preparation."""

from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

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
    tmp_path: Path,
    same_value_episode: bool,
    *,
    historical_tokenless: bool = False,
    redelivery_race: bool = False,
    redelivery_success: bool = False,
    after_application_race: bool = False,
    postcommit_session_race: bool = False,
    first_delivery_success: bool = False,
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

    class PauseOnRedeliveryRead(WorkflowService):
        reads = 0

        async def get_run(self, observed_run_id: str):
            observed = await super().get_run(observed_run_id)
            self.reads += 1
            if redelivery_race and self.reads == 2:
                async with sessions() as operator_session:
                    operator = WorkflowService(operator_session)
                    await operator.apply_pause_run(
                        observed_run_id,
                        reason="manual_pause",
                        error_detail="new operator pause",
                    )
            return observed

        async def apply_resume_run(self, observed_run_id: str, **kwargs: Any):
            accepted = await super().apply_resume_run(observed_run_id, **kwargs)
            if after_application_race:
                async with sessions() as operator_session:
                    operator = WorkflowService(operator_session)
                    await operator.apply_pause_run(
                        observed_run_id,
                        reason="manual_pause",
                        error_detail="new operator pause",
                    )
            return accepted

    async def create_service(session):
        if postcommit_session_race:
            return WorkflowService(session)
        return PauseOnRedeliveryRead(session)

    class PauseAfterCommittedReload(AsyncSession):
        async def commit(self) -> None:
            await super().commit()
            self.info["committed"] = True

        async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
            result = await super().execute(statement, *args, **kwargs)
            if self.info.get("committed") and statement.get_execution_options().get(
                "populate_existing"
            ):
                self.info["committed"] = False
                async with sessions() as operator_session:
                    operator = WorkflowService(operator_session)
                    await operator.apply_pause_run(
                        run.id,
                        reason="manual_pause",
                        error_detail="new operator pause",
                    )
            return result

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
            if redelivery_race or redelivery_success:
                await service.apply_resume_run(run.id)

        if historical_tokenless:
            async with sessions() as operator_session:
                operator = WorkflowService(operator_session)
                await operator.apply_pause_run(
                    run.id, reason="manual_pause", error_detail="new operator pause"
                )

        async def prepare(_run_id: str, _payload: dict | None) -> bool:
            async with sessions() as operator_session:
                operator = WorkflowService(operator_session)
                if (
                    not historical_tokenless
                    and not after_application_race
                    and not postcommit_session_race
                    and not first_delivery_success
                ):
                    if same_value_episode:
                        await operator.apply_resume_run(run.id)
                    await operator.apply_pause_run(
                        run.id,
                        reason="manual_pause",
                        error_detail=None if same_value_episode else "new operator pause",
                    )
            return True

        consumer_sessions = (
            async_sessionmaker(engine, expire_on_commit=False, class_=PauseAfterCommittedReload)
            if postcommit_session_race
            else sessions
        )
        consumer = SignalConsumer(consumer_sessions, create_service, workflow_preparer=prepare)
        await consumer._process_run(run.id)

        async with sessions() as session:
            persisted = await RunRepository(session).get(run.id)
            if redelivery_success or first_delivery_success:
                assert persisted.status == RunStatus.ACTIVE
                events = await create_wired_event_store_v2(session).get_stream(run.id)
                assert sum(event.event_type == "run_status_changed" for event in events) == 3
            else:
                assert persisted.status == RunStatus.PAUSED
                assert persisted.pause_reason == "manual_pause"
                assert persisted.last_error == (
                    None if same_value_episode else "new operator pause"
                )
        assert (run.id in consumer._active_workflows) is (
            redelivery_success or first_delivery_success
        )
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


async def test_resume_redelivery_does_not_rearm_after_new_operator_pause(
    tmp_path: Path,
) -> None:
    await _check_queued_resume_during_preparation(
        tmp_path, same_value_episode=False, redelivery_race=True
    )


async def test_resume_redelivery_rearms_accepted_active_episode_once(tmp_path: Path) -> None:
    await _check_queued_resume_during_preparation(
        tmp_path, same_value_episode=False, redelivery_success=True
    )


async def test_accepted_resume_does_not_rearm_after_new_operator_pause(
    tmp_path: Path,
) -> None:
    await _check_queued_resume_during_preparation(
        tmp_path, same_value_episode=False, after_application_race=True
    )


async def test_committed_resume_reload_cannot_rearm_after_new_operator_pause(
    tmp_path: Path,
) -> None:
    await _check_queued_resume_during_preparation(
        tmp_path, same_value_episode=False, postcommit_session_race=True
    )


async def test_first_resume_delivery_registers_one_active_workflow(tmp_path: Path) -> None:
    await _check_queued_resume_during_preparation(
        tmp_path, same_value_episode=False, first_delivery_success=True
    )
