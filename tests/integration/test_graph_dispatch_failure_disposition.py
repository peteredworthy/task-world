"""No-start dispatch failures preserve cause without inventing runtime death."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import pytest
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from httpx import ASGITransport, AsyncClient
from orchestrator.api import create_app

from orchestrator.config import AgentRunnerType
from orchestrator.db import (
    GraphOutboxModel,
    RunRepository,
    create_engine,
    create_session_factory,
    init_db,
)
from orchestrator.graph import (
    FailureRecord,
    project_graph_projection_snapshot,
    initial_projection,
    reduce_event,
    leases_view,
    output_record_payloads_view,
    node_states_view,
    execution_attempts_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchExecutor,
    GraphEventStore,
    read_graph_lifecycle_view,
    seed_run,
    OutboxItem,
    read_execution_budget_state,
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
    SubmitAgent,
)
from orchestrator.workflow import GraphRunDriver, SignalConsumer


class InvalidContractFactory:
    """Concrete collaborator that throws inside the dispatch typed catch."""

    def __init__(self, *, late: bool = False) -> None:
        self.create_calls = 0
        self.execute_starts = 0
        self.late = late

    def create_runner(self, context: Any) -> Any:
        self.create_calls += 1
        if self.late:
            return LateInvalidContractRunner(self)
        raise AgentConfigError("scripted", "durable runner configuration invalid")


class LateInvalidContractRunner(SubmitAgent):
    def __init__(self, factory: InvalidContractFactory) -> None:
        super().__init__()
        self.factory = factory

    async def execute(self, context: Any, *args: Any, **kwargs: Any) -> Any:
        from orchestrator.graph_runtime.errors import InvalidExecutionContractError

        self.factory.execute_starts += 1
        (Path(context.working_dir) / "late-contract.txt").write_text("unaccepted mutation\n")
        raise InvalidExecutionContractError("late adapter contract defect")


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
    budget_config = (
        {"graph_execution_budget": {"max_runner_starts": 16, "max_executions_per_node": 1}}
        if case in {"invalid_prompt_contract", "late_invalid_contract"}
        else None
    )
    await _create_graph_run(
        session_factory, routine, run_id=run_id, repo=repo, config=budget_config
    )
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
    contract_factory = InvalidContractFactory(late=case == "late_invalid_contract")

    class TransientContextExecutor(GraphDispatchExecutor):
        """Real delivery collaborator with a single DB transport interruption."""

        delivery_calls = 0

        async def _build_dispatch_context(self, item: OutboxItem) -> Any:
            self.delivery_calls += 1
            if case == "transient_delivery" and self.delivery_calls == 1:
                raise OperationalError("SELECT graph context", {}, OSError("temporary DB I/O"))
            context = await super()._build_dispatch_context(item)
            if case == "invalid_prompt_contract":
                return replace(
                    context,
                    node_kind="verifier",
                    node_payload={"semantic_stage": "plan_verification"},
                )
            return context

    stores: list[Any] = []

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
        executor = TransientContextExecutor(
            sf,
            ctl,
            contract_factory,
            worktree_path=Path(worktree_path),
            artifact_store=artifact_store,
        )
        stores.append(artifact_store)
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

    if case == "late_invalid_contract":
        consumer = SignalConsumer(session_factory, _create_service, graph_runner=driver.run)
        await consumer._process_run(run_id)
        await consumer.stop()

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
        budget = await read_execution_budget_state(session, run_id, now=clock.now())

    # Redelivery after an acknowledgement loss/restart uses a fresh executor.
    head_before = await controller.current_position(run_id)
    redelivery_executor = GraphDispatchExecutor(
        session_factory,
        controller,
        contract_factory,
        worktree_path=repo,
        artifact_store=stores[0],
    )
    first = next(row for row in outbox_rows if row.kind == "agent_dispatch")
    redelivery = OutboxItem(
        outbox_id=first.outbox_id,
        event_id=first.event_id,
        run_id=first.run_id,
        kind=first.kind,
        payload=first.payload,
        status=first.status,
        attempts=first.attempts,
        created_at=first.created_at,
        updated_at=first.updated_at,
        next_attempt_at=first.next_attempt_at,
        last_error=first.last_error,
    )
    await redelivery_executor.dispatch(redelivery)
    assert await controller.current_position(run_id) == head_before
    replayed = initial_projection()
    for event in events:
        replayed = reduce_event(replayed, event)
    fresh = await controller.read_projection(run_id)
    assert leases_view(fresh) == leases_view(replayed)
    assert node_states_view(fresh) == node_states_view(replayed)
    failure_id = failures[0]["record_id"]
    stored_failure = output_record_payloads_view(fresh)[failure_id]
    replayed_failure = output_record_payloads_view(replayed)[failure_id]
    assert isinstance(stored_failure, FailureRecord)
    assert isinstance(replayed_failure, FailureRecord)
    assert stored_failure.value == replayed_failure.value

    # Exercise the actual product read route over the same disposable database.
    app = create_app(
        db_path=str(root / f"{case}.sqlite"),
        auth_disabled=True,
        spawn_agents=False,
        maintenance_mode=True,
    )
    app.state.session_factory = session_factory
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/runs/{run_id}")
    assert response.status_code == 200, response.text
    api_response = response.json()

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
        "node_states": dict(projection.node_states),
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
            if event_type
            in {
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
        "durable_attempt_states": [
            attempt.state for attempt in execution_attempts_view(fresh).values()
        ],
        "baseline_count": event_types.count("runner_baseline_recorded"),
        "budget_runner_starts": budget.runner_starts if budget else None,
        "late_mutation_present": (repo / "late-contract.txt").exists(),
        "agent_id": agent_id,
        "api_response": api_response,
        "replay_and_redelivery_verified": True,
    }
    await engine.dispose()
    return result_data


pytestmark = pytest.mark.graph_qualification


def _assert_no_start_failure(result: dict[str, Any], case: str) -> None:
    assert result["driver_returned_before_timeout"]
    assert result["actual_execute_starts"] == 0
    assert result["agent_died_event_count"] == 0
    assert result["recovery_retry_event_count"] == 0
    assert result["durable_attempt_states"] == []
    assert result["baseline_count"] == 0
    dispatch = [row for row in result["outbox"] if row["kind"] == "agent_dispatch"]
    assert len(dispatch) == 1
    assert dispatch[0]["attempts"] == (2 if case == "transient_delivery" else 1)
    assert dispatch[0]["status"] == "completed"
    failures = result["accepted_failure_records"]
    assert len(failures) == 1
    value = failures[0]["payload"]
    assert value["phase"] == "dispatch"
    assert value["retryable"] is False
    cause = (
        f"Agent not found: {result['agent_id']}"
        if case == "assembly_missing_agent"
        else "durable runner configuration invalid"
    )
    assert cause in value["reason"]
    assert cause in result["public_lifecycle"]["last_error"]
    assert cause in result["api_response"]["last_error"]
    assert result["api_response"]["status"] == result["public_lifecycle"]["status"]
    assert result["replay_and_redelivery_verified"]
    assert result["active_lease_ids"] == []
    assert not result["runtime_orphan_recovery_counts"]
    assert result["agent_row_exists_after_case"] is (case != "assembly_missing_agent")


async def test_deleted_agent_has_causal_no_start_failure(tmp_path: Path) -> None:
    _assert_no_start_failure(
        await _run_case(tmp_path, "assembly_missing_agent"), "assembly_missing_agent"
    )


async def test_factory_configuration_has_causal_no_start_failure(tmp_path: Path) -> None:
    _assert_no_start_failure(
        await _run_case(tmp_path, "caught_agent_config_error"), "caught_agent_config_error"
    )


async def test_prompt_contract_is_preflighted_before_factory_and_baseline(tmp_path: Path) -> None:
    result = await _run_case(tmp_path, "invalid_prompt_contract")
    assert result["factory_create_runner_calls"] == 0
    assert result["actual_execute_starts"] == 0
    assert result["active_lease_ids"] == []
    assert result["agent_died_event_count"] == 0
    assert result["recovery_retry_event_count"] == 0
    assert result["durable_attempt_states"] == []
    assert result["baseline_count"] == result["budget_runner_starts"] == 0
    assert "complete stage contract" in result["public_lifecycle"]["last_error"]


async def test_late_owned_contract_defect_restores_and_terminates_without_retry(
    tmp_path: Path,
) -> None:
    result = await _run_case(tmp_path, "late_invalid_contract")
    assert result["driver_returned_before_timeout"]
    assert result["actual_execute_starts"] == result["factory_create_runner_calls"] == 1
    assert result["durable_attempt_states"] == ["recovered"]
    assert result["baseline_count"] == result["budget_runner_starts"] == 1
    assert result["agent_died_event_count"] == result["recovery_retry_event_count"] == 0
    assert result["active_lease_ids"] == []
    assert not result["late_mutation_present"]
    assert result["api_response"]["status"] == "paused"
    assert "late adapter contract defect" in result["api_response"]["last_error"]
    assert any(
        "late adapter contract defect" in str(record)
        for record in result["accepted_failure_records"]
    )


async def test_transient_context_db_delivery_retries_before_no_start_disposition(
    tmp_path: Path,
) -> None:
    _assert_no_start_failure(await _run_case(tmp_path, "transient_delivery"), "transient_delivery")
