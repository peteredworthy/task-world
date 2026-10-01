import asyncio
import tempfile
import json
from pathlib import Path
from datetime import datetime, UTC
from orchestrator.config import RoutineConfig, StepConfig, TaskConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import node_attempts_view, node_payload_view, leases_view
from orchestrator.graph_runtime import (
    GraphEventStore,
    request_graph_clarification,
    read_graph_clarifications,
)
from orchestrator.workflow import ClarificationQuestion, InMemorySignalTransport, SignalQueue
from tests.integration.test_graph_run_driver import _create_graph_run, _init_repo
from tests.integration.test_graph_runner_e2e import _seed_active_run, FixedClock, SequentialIds


async def main():
    root = Path(tempfile.mkdtemp(prefix="gap-r01-", dir="/private/tmp"))
    engine = create_engine(str(root / "test.db"))
    factory = create_session_factory(engine)
    routine = RoutineConfig(
        id="compound",
        name="Compound",
        steps=[
            StepConfig(id=step, title=step, tasks=[TaskConfig(id="T-01", title=step)])
            for step in ("S-01", "S-02")
        ],
    )
    await init_db(engine)
    repo = root / "repo"
    _init_repo(repo)
    await _create_graph_run(factory, routine, run_id="gap-r01", repo=repo)
    controller = await _seed_active_run(
        factory, "gap-r01", FixedClock(), SequentialIds(), routine=routine
    )
    await controller.handle_command(
        "gap-r01",
        await controller.current_position("gap-r01"),
        "schedule_tick",
        {"lease_seconds": 60, "max_grants": 1},
    )
    async with factory() as s:
        p, _, _ = await GraphEventStore(s).load_projection_with_tail(
            "gap-r01", persist_checkpoint=False
        )
        worker = next(
            node_payload_view(p, n)
            for n in node_attempts_view(p)
            if node_payload_view(p, n)["kind"] == "worker"
            and node_payload_view(p, n)["step_id"] == "S-02"
        )
        matching = [
            lease.model_dump(mode="json")
            for lease in leases_view(p).values()
            if lease.node_id == worker["node_id"]
        ]
        before = await controller.current_position("gap-r01")
        try:
            await request_graph_clarification(
                s,
                SignalQueue(InMemorySignalTransport()),
                run_id="gap-r01",
                node_id=worker["node_id"],
                task_id="T-01",
                step_id="S-02",
                execution_id="fabricated-not-an-execution",
                attempt_num=node_attempts_view(p)[worker["node_id"]],
                request_id="fabricated-request",
                questions=[
                    ClarificationQuestion(
                        id="q", question="Unauthorized question", question_type="free_text"
                    )
                ],
                requested_at=datetime.now(UTC),
            )
            await s.commit()
            history = await read_graph_clarifications(s, "gap-r01", "T-01", step_id="S-02")
            print(
                json.dumps(
                    {
                        "accepted": True,
                        "leases": matching,
                        "node": worker,
                        "stored": [x.model_dump(mode="json") for x in history],
                        "before": before,
                        "after": await controller.current_position("gap-r01"),
                    },
                    default=str,
                )
            )
        except Exception as e:
            print(
                json.dumps(
                    {
                        "accepted": False,
                        "error": str(e),
                        "type": type(e).__name__,
                        "leases": matching,
                        "before": before,
                        "after": await controller.current_position("gap-r01"),
                        "pending": len(
                            await read_graph_clarifications(s, "gap-r01", "T-01", step_id="S-02")
                        ),
                    }
                )
            )
    await engine.dispose()


asyncio.run(main())
