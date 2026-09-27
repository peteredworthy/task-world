"""Observe the remaining conditional-forward accounting gap with disposable SQLite."""

import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
import tempfile

from behavior_probe import step_config, verify_run
from orchestrator.config import RoutineConfig, TaskStatus
from orchestrator.db import SqliteEventStore, create_engine, create_session_factory, init_db
from orchestrator.state import StepState, TaskState
from orchestrator.workflow import StepDecisionContext, WorkflowService, decide_step_progression


async def main():
    with tempfile.TemporaryDirectory(prefix="forward-tracker-proof-") as directory:
        engine = create_engine(str(Path(directory) / "proof.db"))
        await init_db(engine)
        sessions = create_session_factory(engine)
        try:
            run = verify_run()
            run.steps.extend(
                [
                    StepState(
                        id="middle",
                        config_id="middle",
                        tasks=[TaskState(id="midtask", config_id="midtask")],
                    ),
                    StepState(
                        id="last",
                        config_id="last",
                        tasks=[TaskState(id="lasttask", config_id="lasttask")],
                    ),
                ]
            )
            run.routine_embedded = {
                "id": "r",
                "name": "r",
                "steps": [
                    {
                        **step_config("s", "t"),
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
                    step_config("middle", "midtask"),
                    step_config("last", "lasttask"),
                ],
            }
            async with sessions() as session:
                service = WorkflowService(session)
                await service.create_run(run)
                await service.apply_start_run(run.id)
                candidate = await service.get_run(run.id)
                candidate.steps[0].tasks[0].status = TaskStatus.COMPLETED
                decision = decide_step_progression(
                    candidate,
                    RoutineConfig.model_validate(run.routine_embedded),
                    StepDecisionContext(
                        now=datetime(2026, 9, 26, tzinfo=UTC), identity_seed="probe"
                    ),
                )
                await service.complete_verification(run.id, "task")
                result = await service.get_run(run.id)
                events = await SqliteEventStore(session).get_stream(run.id)
                print(
                    json.dumps(
                        {
                            "policy_expected_tracker": decision.run.transition_tracker.model_dump(),
                            "persisted_tracker": result.transition_tracker.model_dump(),
                            "persisted_index": result.current_step_index,
                            "progression_events": [
                                event.event_type
                                for event in events
                                if event.event_type.startswith(("step_", "run_step"))
                            ],
                        }
                    )
                )
        finally:
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
