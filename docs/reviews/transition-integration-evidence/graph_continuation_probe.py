import asyncio
import tempfile
from pathlib import Path
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.workflow import WorkflowService, SignalConsumer
from orchestrator.graph_runtime import read_graph_lifecycle_view
from tests.integration.test_graph_run_driver import (
    _create_graph_run,
    _init_repo,
    _routine,
    _create_service,
)
from tests.integration.test_graph_runner_e2e import FixedClock, SequentialIds, _seed_active_run


async def main():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d)
        engine = create_engine(path / "proof.db")
        await init_db(engine)
        sessions = create_session_factory(engine)
        repo = path / "repo"
        _init_repo(repo)
        routine = _routine()
        rid = "graph-continuation"
        await _create_graph_run(sessions, routine, run_id=rid, repo=repo)
        await _seed_active_run(sessions, rid, FixedClock(), SequentialIds(), routine=routine)
        async with sessions() as session:
            await WorkflowService(session).pause_run(rid, reason="manual_pause")
        await SignalConsumer(sessions, _create_service)._process_run(rid)
        async with sessions() as session:
            before = await read_graph_lifecycle_view(session, rid)
            print("before", before.status, before.pause_reason)
            print("queued", await WorkflowService(session).enqueue_clarification_resume(rid))

        async def observe(rid):
            pass

        consumer = SignalConsumer(sessions, _create_service, graph_runner=observe)
        await consumer._process_run(rid)
        async with sessions() as session:
            after = await read_graph_lifecycle_view(session, rid)
            print("after", after.status, after.pause_reason)
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
