"""Disposable real-driver probe for dispatch assembly/catch disposition.

Run from the repository root with:
  env UV_CACHE_DIR=/private/tmp/task-world-uv-cache PYTHONPATH=$PWD/src:$PWD \
    uv run --no-sync --offline python docs/reviews/architecture-deep-analysis-2026-10-01/evidence/probe_dispatch_disposition.py

Uses temporary SQLite/Git state and no model calls. It imports existing
integration driver harness helpers; it does not edit production or test files.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select

from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    GraphOutboxModel,
    RunRepository,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import project_graph_projection_snapshot
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    read_graph_lifecycle_view,
    seed_run,
)
from orchestrator.runners import (
    AgentConfigError,
    AgentNotFoundError,
    AgentService,
    CreateAgentRequest,
)
from tests.integration.test_graph_run_driver import (
    FixedClock,
    SequentialIds,
    _create_graph_run,
    _create_service,
    _init_repo,
    _routine,
)
from orchestrator.workflow import GraphRunDriver


class InvalidContractFactory:
    """Concrete collaborator that throws inside the dispatch typed catch."""

    def __init__(self) -> None:
        self.create_calls = 0
        self.execute_starts = 0

    def create_runner(self, context: Any) -> Any:
        self.create_calls += 1
        raise AgentConfigError("scripted", "durable runner configuration invalid")


async def _new_agent(session_factory: Any, name: str) -> str:
    async with session_factory() as session:
        created = await AgentService(session).create_agent(
            CreateAgentRequest(
                name=name,
                system_prompt="scripted probe only",
                default_prompt="scripted probe only",
            )
        )
        return created.id


async def _run_case(root: Path, case: str) -> dict[str, Any]:
    engine = create_engine(root / f"{case}.sqlite")
    await init_db(engine)
    session_factory = create_session_factory(engine)
    repo = root / f"repo-{case}"
    _init_repo(repo)
    agent_id = await _new_agent(session_factory, f"probe-{case}")
    routine = _routine().model_copy(update={"builder_agent": agent_id})
    run_id = f"probe-{case}"
    await _create_graph_run(session_factory, routine, run_id=run_id, repo=repo)
    clock = FixedClock()
    ids = SequentialIds()
    await seed_run(session_factory, routine, run_id=run_id, clock=clock, id_gen=ids)
    controller = GraphController(session_factory, clock, ids, auto_dispatch=False)
    for command in ("accept_run", "start"):
        await controller.handle_command(run_id, await controller.current_position(run_id), command)

    if case == "assembly_missing_agent":
        # This is the service called by DELETE /api/agents/{agent_id}; route
        # source is checked separately because this probe has no live API app.
        async with session_factory() as session:
            await AgentService(session).delete_agent(agent_id)
    contract_factory = InvalidContractFactory()

    def runtime_builder(
        sf: Any,
        clock_arg: Any,
        id_gen_arg: Any,
        *,
        worktree_path: str | Path,
        runner_type: AgentRunnerType,
        runner_config: dict[str, Any] | None = None,
        artifact_store: Any,
    ) -> tuple[GraphController, GraphDispatchExecutor]:
        del runner_type, runner_config
        ctl = GraphController(sf, clock_arg, id_gen_arg, auto_dispatch=False)
        executor = GraphDispatchExecutor(
            sf,
            ctl,
            contract_factory,
            worktree_path=Path(worktree_path),
            artifact_store=artifact_store,
        )
        return ctl, executor

    async def advance(seconds: float) -> None:
        clock.advance(seconds)
        await asyncio.sleep(0)

    driver = GraphRunDriver(
        session_factory,
        _create_service,
        clock=clock,
        id_gen=ids,
        runtime_builder=runtime_builder,
        sleep=advance,
    )
    start = time.perf_counter()
    try:
        result = await asyncio.wait_for(driver.run(run_id), timeout=15.0)
        returned_before_timeout = True
        outcome: dict[str, Any] = {
            "completed": result.completed,
            "run_state": result.run_state,
            "blocked_reason": result.blocked_reason,
        }
    except asyncio.TimeoutError:
        returned_before_timeout = False
        outcome = {"timeout_seconds": 15.0, "driver_cancelled": True}

    async with session_factory() as session:
        events = await GraphEventStore(session).read_run(run_id)
        outbox_rows = (
            await session.scalars(
                select(GraphOutboxModel)
                .where(GraphOutboxModel.run_id == run_id)
                .order_by(GraphOutboxModel.outbox_id)
            )
        ).all()
        try:
            await AgentService(session).get_agent(agent_id)
            agent_exists = True
        except AgentNotFoundError:
            agent_exists = False
        event_types = [event.event_type for event in events]
        failures = [
            dict(event.payload)
            for event in events
            if event.event_type == "output_record_accepted"
            and event.payload.get("record_type") == "failure_record"
        ]
        projection = project_graph_projection_snapshot(events)
        health = await GraphEventStore(session).read_bounded_graph_health(run_id, detail_limit=1)
        lifecycle = await read_graph_lifecycle_view(session, run_id)
        legacy_run = await RunRepository(session).get(run_id)

    duration = time.perf_counter() - start
    result_data = {
        "case": case,
        "run_id": run_id,
        "elapsed_seconds": round(duration, 3),
        "driver_returned_before_timeout": returned_before_timeout,
        "clock_now": clock.now().isoformat(),
        "driver_outcome": outcome,
        "canonical_graph_run_state": health.run_state,
        "public_lifecycle": {
            "status": lifecycle.status,
            "last_error": lifecycle.last_error,
            "available_actions": list(lifecycle.available_actions),
        },
        "legacy_run_status": getattr(legacy_run.status, "value", legacy_run.status),
        "node_states": projection.node_states,
        "active_lease_ids": sorted(projection.active_leases),
        "runtime_orphan_recovery_counts": projection.runtime_orphan_recovery_counts,
        "outbox": [
            {
                "kind": row.kind,
                "status": row.status,
                "attempts": row.attempts,
                "last_error": row.last_error,
            }
            for row in outbox_rows
        ],
        "accepted_failure_records": failures,
        "event_counts": {
            event_type: event_types.count(event_type)
            for event_type in sorted(set(event_types))
            if event_type in {
                "agent_dispatch_requested",
                "agent_died",
                "runtime_retry_scheduled",
                "output_record_accepted",
                "runner_execution_finalized",
                "run_lifecycle_changed",
            }
        },
        "recovery_retry_event_count": event_types.count("runtime_retry_scheduled"),
        "agent_died_event_count": event_types.count("agent_died"),
        "agent_row_exists_after_case": agent_exists,
        "factory_create_runner_calls": contract_factory.create_calls,
        "actual_execute_starts": contract_factory.execute_starts,
    }
    await engine.dispose()
    return result_data


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="lifecycle-disposition-probe-") as raw:
        root = Path(raw)
        results = [
            await _run_case(root, "assembly_missing_agent"),
            await _run_case(root, "caught_agent_config_error"),
        ]
        print(json.dumps({"probe": "dispatch_disposition", "results": results}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
