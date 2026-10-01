"""Historical started-event recovery probe against disposable storage only."""
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from sqlalchemy import select
from orchestrator.db import EventV2Model
from orchestrator.graph_runtime.errors import ProcessQuiescenceError
from orchestrator.graph_runtime.process_ownership import read_runner_process_identity, observe_runner_process, RunnerProcessState
from orchestrator.workflow import GraphRunnerRuntimeObserved
from tests.integration.test_graph_post_exit_process_ownership import _run_post_exit_probe


async def main():
    with tempfile.TemporaryDirectory(prefix="historical-identity-") as directory:
        engine, executor, context, *_ = await _run_post_exit_probe(Path(directory), detached_writer=False)
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
        identity = read_runner_process_identity(process.pid)
        assert identity is not None
        try:
            await executor._record_runner_runtime_observation(context, runner_type="cli_subprocess", identity=identity,
                state="exact_identity_available", reason="historical incomplete identity fixture")
            async with executor._session_factory() as session:
                row = await session.scalar(select(EventV2Model).where(EventV2Model.aggregate_id == context.run_id,
                    EventV2Model.event_type == "graph_runner_runtime_observed"))
                raw = json.loads(row.payload)
                raw.update(state="started", process_create_time=None, command_sha256=None)
                # Only emulate an older accepted row in this disposable test database.
                row.payload = json.dumps(raw)
                await session.commit()
            normalized = GraphRunnerRuntimeObserved.model_validate(raw)
            assert normalized.state == "invalid_metadata" and normalized.pid is None
            try:
                await executor._ensure_previous_writer_gone(context.run_id, context.execution_id)
            except ProcessQuiescenceError as error:
                recovery_error = str(error)
            else:
                raise AssertionError("historical incomplete identity was accepted as exited")
            observed = observe_runner_process(identity)
            assert observed is RunnerProcessState.ALIVE
            print(json.dumps({"stored_state": raw["state"], "stored_pid_present": raw["pid"] is not None,
                "stored_create_time": raw["process_create_time"], "normalized_state": normalized.state,
                "normalized_root_error": normalized.root_error, "recovery_returned": False,
                "recovery_error": recovery_error,
                "reported_root_immediate_state": observed.value}, indent=2))
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
            await engine.dispose()


asyncio.run(main())
