"""Cold lifecycle readback and operator actions against a running graph."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from orchestrator.api import create_app
from orchestrator.db import init_db
from orchestrator.graph import (
    build_projection,
    execution_attempts_view,
    leases_view,
    pending_clarifications_view,
)
from orchestrator.graph_runtime import GraphEventStore, RunnerOwnedProcessRegistry
from orchestrator.workflow import SignalConsumer
from tests.integration.test_graph_activity_stream import (
    ClarificationAgent,
    OutputAgent,
    PausedBuilderAgent,
    _driver,
)
from tests.integration.test_graph_gate_restart_ownership import _RestartIds
from tests.integration.test_graph_run_driver import (
    FixedClock,
    _create_graph_run,
    _create_service,
    _events,
    _init_repo,
    _routine,
    _shared_driver,
    _workflow_events,
)

pytestmark = [pytest.mark.slow, pytest.mark.graph_qualification]


async def _read_stopped(app: Any, client: AsyncClient, run_id: str, status: str) -> dict[str, Any]:
    """Read without rebuilding state, and compare every owner with an event-only replay."""
    sessions = app.state.session_factory
    url = f"/api/runs/{run_id}"
    events = await _events(sessions, run_id)
    workflow = await _workflow_events(sessions, run_id)
    detail = (await client.get(url)).json()
    assert detail["status"] == status, detail
    pending = (await client.get(f"{url}/pending-actions")).json()
    async with sessions() as session:
        store = GraphEventStore(session)
        projection, _, _ = await store.load_projection_with_tail(run_id, persist_checkpoint=False)
        retained = await store.read_run_projection(run_id)
    assert projection == build_projection(retained)
    # Full envelopes contain bodies intentionally omitted from checkpoints.
    full = build_projection(events)
    assert leases_view(projection) == leases_view(full)
    assert execution_attempts_view(projection) == execution_attempts_view(full)
    assert pending_clarifications_view(projection) == pending_clarifications_view(full)
    assert await _events(sessions, run_id) == events
    assert await _workflow_events(sessions, run_id) == workflow
    leases = leases_view(projection)
    attempts = execution_attempts_view(projection)
    assert all(lease.state not in {"active", "suspended"} for lease in leases.values())
    assert all(attempt.state in {"recovered", "finalized"} for attempt in attempts.values())
    return {
        "status": status,
        "reason": detail["pause_reason"],
        "pending": pending,
        "events": len(events),
        "workflow": len(workflow),
        "leases": {key: value.state for key, value in leases.items()},
        "attempts": {key: value.state for key, value in attempts.items()},
    }


async def _stop_in_first_process(root: Path, action: str) -> None:
    repo = root / "repo"
    _init_repo(repo)
    app = create_app(db_path=str(root / "run.db"), artifact_project_root=repo)
    await init_db(app.state.engine)
    sessions = app.state.session_factory
    run_id = f"lifecycle-{action}"
    url = f"/api/runs/{run_id}"
    await _create_graph_run(
        sessions, _routine(), run_id=run_id, repo=repo, config={"task_units": True}
    )
    worker = ClarificationAgent() if action == "clarification" else PausedBuilderAgent()
    owners = RunnerOwnedProcessRegistry()
    driver = _driver(
        sessions,
        repo=repo,
        agents={"worker": worker},
        on_agent_output=None,
        process_registry=owners,
    )
    consumer = SignalConsumer(
        sessions,
        _create_service,
        graph_runner=driver.run,
        graph_execution_quiescence_preparer=owners.prepare_run_quiescence,
        graph_execution_quiescer=owners.quiesce_run,
        graph_safe_effect_drainer=driver.quiesce_run,
        graph_owner_checker=owners.has_run_owners,
    )
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            start = await client.post(f"{url}/start")
            assert start.status_code == 202, start.text
            await consumer._process_run(run_id)
            if isinstance(worker, PausedBuilderAgent):
                await asyncio.wait_for(worker.started.wait(), timeout=30)
                assert owners.run_owner_count(run_id) == 1
                draft = repo / "paused-draft.txt"
                refused = await client.post(
                    f"{url}/review/revert-file", json={"file_path": draft.name}
                )
                assert refused.status_code == 409 and "runner" in refused.text, refused.text
                assert draft.read_text() == "work before pause\n"
                requested = await client.post(f"{url}/{action}")
                assert requested.status_code == 202, requested.text
                assert owners.run_owner_count(run_id) == 1
            else:
                async with asyncio.timeout(30):
                    while consumer.graph_driver_ownership(run_id).owned:
                        await asyncio.sleep(0.02)
            stopping = (await client.get(url)).json()
            assert stopping["status"] == "stopping", stopping
            await consumer._process_run(run_id)
            assert not consumer.graph_driver_ownership(run_id).owned
            assert not owners.has_run_owners(run_id)
            status = "cancelled" if action == "cancel" else "paused"
            receipt = await _read_stopped(app, client, run_id, status)
            (root / "stopped.json").write_text(json.dumps(receipt))
    finally:
        await consumer.stop()
        await app.state.engine.dispose()


async def test_manual_pause_resumes_the_saved_worker_draft(tmp_path: Path) -> None:
    await _restart_after_stop(tmp_path, "pause")


async def test_cancel_stays_terminal_without_an_owner_after_restart(tmp_path: Path) -> None:
    await _restart_after_stop(tmp_path, "cancel")


async def test_exact_clarification_reaches_worker_and_verifier_once_after_restart(
    tmp_path: Path,
) -> None:
    await _restart_after_stop(tmp_path, "clarification")


async def _restart_after_stop(tmp_path: Path, action: str) -> None:
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import asyncio, sys; from pathlib import Path; "
        "from tests.integration.test_backend_recovery_lifecycle import _stop_in_first_process; "
        "asyncio.run(_stop_in_first_process(Path(sys.argv[1]), sys.argv[2]))",
        str(tmp_path),
        action,
    )
    try:
        assert await asyncio.wait_for(child.wait(), timeout=60) == 0
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()

    repo = tmp_path / "repo"
    run_id = f"lifecycle-{action}"
    url = f"/api/runs/{run_id}"
    app = create_app(db_path=str(tmp_path / "run.db"), artifact_project_root=repo)
    sessions = app.state.session_factory
    worker, verifier = OutputAgent([]), OutputAgent([], grade="A")
    dispatches: list[str] = []
    driver = _shared_driver(
        sessions,
        repo=repo,
        agents={"worker": worker, "verifier": verifier},
        dispatch_order=dispatches,
        clock=FixedClock(),
        ids=_RestartIds(),
    )
    consumer = SignalConsumer(sessions, _create_service, graph_runner=driver.run)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            receipt = json.loads((tmp_path / "stopped.json").read_text())
            assert await _read_stopped(app, client, run_id, receipt["status"]) == receipt
            if action == "cancel":
                assert receipt["pending"] == []
                assert (await client.post(f"{url}/resume")).status_code == 409
                assert not dispatches
                return
            if action == "clarification":
                (pending,) = receipt["pending"]
                request = pending["clarification_request"]
                respond = f"{url}/tasks/{pending['task_id']}/clarifications/{request['id']}/respond"
                answer = {
                    "answers": [
                        {
                            "question_id": request["questions"][0]["id"],
                            "free_text": "Only workspace members",
                        }
                    ]
                }
                assert (await client.post(respond, json=answer)).status_code == 200
                assert (await client.post(respond, json=answer)).status_code == 409
                draft, content = "clarification-draft.txt", "rough draft\n"
            else:
                assert receipt["pending"] == []
                assert (await client.post(f"{url}/resume")).status_code == 202
                draft, content = "paused-draft.txt", "work before pause\n"
            await consumer._process_run(run_id)
            async with asyncio.timeout(60):
                while consumer.graph_driver_ownership(run_id).owned:
                    await asyncio.sleep(0.02)
            completed = await _read_stopped(app, client, run_id, "completed")
            assert completed["pending"] == []
            assert dispatches == ["worker", "verifier"]
            assert (repo / draft).read_text() == content
            if action == "clarification":
                assert all(
                    "Only workspace members" in agent.prompts[0] for agent in (worker, verifier)
                )
                events = await _events(sessions, run_id)
                assert sum(event.event_type == "clarification_answered" for event in events) == 1
    finally:
        await consumer.stop()
        await app.state.engine.dispose()
