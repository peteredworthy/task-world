"""A reliable-plan decision can revise its declared task unit in place."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

import pytest

from orchestrator.config import AgentRunnerType
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    Actor,
    ActorKind,
    FakeClock,
    PatchCommandContext,
    SequentialIdGenerator,
    build_projection,
    compile_batch_decision,
    compile_verification_decision,
    compile_work_result,
    input_bindings_for_node_view,
    node_payload_view,
    node_states_view,
    reduce_event,
    task_units_view,
)
from orchestrator.graph_runtime import (
    GraphController,
    GraphDispatchContext,
    GraphEventStore,
    StaticGraphAgentFactory,
)
from orchestrator.runners import AgentRunner, create_agent_runner
from tests.integration.test_corrective_successor_authority import _events, _fixture
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    _callback_payload,
    durable_event,
    member_delivery_payload,
    unit_routine,
)

pytestmark = pytest.mark.graph_qualification


def _check_payload(
    run: UnitRun,
    node_id: str,
    lease: dict[str, Any],
    revision: int,
    verdict: Literal["pass", "fail"],
) -> dict[str, Any]:
    payload = member_delivery_payload(
        run.projection,
        node_id,
        lease,
        verdict=verdict,
        sequence=revision,
        observed_graph_position=len(run.events) - 1,
    )
    value = payload["payload"]["output_records"][0]["value"]
    command = node_payload_view(run.projection, node_id)["command_definition"]
    snapshot = lease["base_snapshot_id"]
    value.update(
        command_id=node_id,
        command=command,
        command_text=command["command"],
        timeout_seconds=300.0,
        execution_snapshot_id=snapshot,
        execution_snapshot_ref=f"refs/orchestrator/snapshots/{snapshot}",
        execution_worktree_path="/tmp/unit-run",
        source_worktree_path="/tmp/unit-run",
        source="node_command_definition",
        environment_policy={
            "cwd": "/tmp/unit-run",
            "source_worktree_path": "/tmp/unit-run",
            "snapshot_id": snapshot,
            "env": "inherited",
            "shell": True,
            "dependency_provisioning": [],
        },
    )
    return payload


async def _exercise_reliable_decision_revision(
    tmp_path: Path,
    failure_source: str,
) -> None:
    fixture = _fixture()
    receipt = fixture["receipts"]["351"]
    run_id = fixture["source_run_id"]
    # Use the captured execution through the planner's completion witness. The
    # public planner-step admission guard stays in place until slice 8, so the
    # future unit mode is enabled only in this isolated history.
    captured = [
        item.model_copy(
            update={
                "payload": {
                    **item.payload,
                    "value": {**item.payload["value"], "task_units": True},
                }
            }
        )
        if item.event_type == "output_record_accepted"
        and item.payload.get("record_id") == "routine-snapshot-record"
        else item
        for item in _events()[:360]
    ]
    engine = create_engine(tmp_path / "reliable-unit-revision.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    try:
        async with sessions() as session:
            await GraphEventStore(session).append_events(run_id, 0, captured)
            await session.commit()
        projection = await controller.read_projection(run_id)
        decision = compile_batch_decision(
            projection,
            node_id=receipt["node_id"],
            decision_request_id=receipt["decision_request_id"],
            base_graph_position=360,
            answer=receipt["answer"],
        )
        accepted = await controller.handle_command(
            run_id,
            360,
            "submit_patch",
            {"patch_id": decision.patch_id, "base_graph_position": 360, "ops": list(decision.ops)},
            context=PatchCommandContext(
                run_id=run_id,
                current_graph_position=360,
                proposed_by_node_id=receipt["node_id"],
                actor_role="planner",
                actor=Actor(kind=ActorKind.CONTROLLER),
            ),
        )
        assert accepted.events[0].event_type == "graph_patch_accepted", accepted.events
        assert sum(e.event_type == "task_unit_declared" for e in accepted.events) == 1
        projection = await controller.read_projection(run_id)
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)

        run = UnitRun(unit_routine(steps=1), run_id=run_id, projection=projection, events=events)
        # The captured planner's accepted callback and lease release follow its
        # patch. Replay those real receipts against the newly declared unit.
        for original in _events()[390:397]:
            event = durable_event(original, len(run.events))
            run.projection = reduce_event(run.projection, event, enforce_relationships=True)
            run.events.append(event)

        unit = next(iter(task_units_view(run.projection).values())).unit
        worker = unit.worker_node_id
        verifier = next(
            node
            for node in unit.evaluator_node_ids
            if node_payload_view(run.projection, node)["kind"] == "verifier"
        )
        check = next(node for node in unit.evaluator_node_ids if node != verifier)
        assert worker != verifier
        assignments = {
            node: deepcopy(
                node_payload_view(run.projection, node)["reliable_plan_assignment_carrier"]
            )
            for node in (worker, verifier)
        }
        models = {
            node: node_payload_view(run.projection, node)["runner_model_override"]
            for node in (worker, verifier)
        }
        assert assignments[worker] == assignments[verifier]
        assert models[worker] != models[verifier]
        assert (
            node_payload_view(run.projection, worker)["reliable_plan_assignment_role"]
            == "correction_worker"
        )
        assert (
            node_payload_view(run.projection, verifier)["reliable_plan_assignment_role"]
            == "verifier"
        )

        selected: list[tuple[AgentRunnerType, str, str]] = []

        def build_runner(
            runner_type: AgentRunnerType,
            runner_config: dict[str, Any],
            *,
            run_id: str,
            phase: str,
        ) -> AgentRunner:
            assert run_id == fixture["source_run_id"]
            selected.append((runner_type, runner_config["model"], phase))
            return create_agent_runner(runner_type, runner_config, run_id=run_id, phase=phase)

        factory = StaticGraphAgentFactory(
            AgentRunnerType.CODEX_SERVER, {"model": "unsealed-default"}, runner_builder=build_runner
        )

        first_snapshot: str | None = None
        old_check_record: str | None = None
        for _ in range(12):
            leased = run.tick()
            unit = next(iter(task_units_view(run.projection).values())).unit
            if unit.revision == 2 and check in leased:
                assert verifier not in leased, "verifier must wait for the revised check"
            for node_id in leased:
                lease = run.leases.pop(node_id)
                unit = next(iter(task_units_view(run.projection).values())).unit
                if node_id in {worker, verifier}:
                    node = node_payload_view(run.projection, node_id)
                    assert node is not None
                    factory.create_runner(
                        GraphDispatchContext(
                            run_id=run_id,
                            node_id=node_id,
                            node_kind=node["kind"],
                            node_role=node["role"],
                            node_payload=node,
                            requirements=[],
                            worktree_path=str(tmp_path),
                            lease_id=lease["lease_id"],
                            lease_generation=lease["generation"],
                            execution_id=lease["execution_id"],
                            base_snapshot_id=lease["base_snapshot_id"],
                            dispatch_event_id="dispatch-test",
                            graph_projection=run.projection,
                            graph_events=run.events,
                        )
                    )
                    assert selected[-1] == (
                        AgentRunnerType.CODEX_SERVER,
                        models[node_id],
                        "building" if node_id == worker else "verifying",
                    )
                if node_id == worker:
                    if unit.revision == 2:
                        assert lease["base_snapshot_id"] == first_snapshot
                    payload = member_delivery_payload(
                        run.projection,
                        node_id,
                        lease,
                        verdict="pass",
                        sequence=unit.revision,
                        observed_graph_position=len(run.events) - 1,
                    )
                    state = payload["payload"]["output_records"][1]
                    state["git"] = {
                        "ref": f"refs/orchestrator/snapshots/{state['snapshot_id']}",
                        "tree_sha": "a" * 40,
                        "commit_sha": "b" * 40,
                    }
                    if unit.revision == 1:
                        first_snapshot = state["snapshot_id"]
                    answer = compile_work_result(
                        run.projection,
                        node_id=node_id,
                        decision_request_id=f"worker-request-{unit.revision}",
                        base_graph_position=len(run.events) - 1,
                        answer={"status": "ready", "summary": "Work complete."},
                    )
                    payload["payload"]["output_records"].append(
                        answer.decision_record.model_dump(
                            mode="json", by_alias=True, exclude_none=True
                        )
                    )
                elif node_id == check:
                    verdict = "fail" if unit.revision == 1 and failure_source == "check" else "pass"
                    payload = _check_payload(run, node_id, lease, unit.revision, verdict)
                elif node_id == verifier:
                    bindings = input_bindings_for_node_view(run.projection, verifier)
                    check_record = bindings["check_result_1"].record_ids[0]
                    if unit.revision == 1:
                        old_check_record = check_record
                        static_inputs = {
                            port: bindings[port] for port in ("requirement_1", "routine_snapshot")
                        }
                    else:
                        assert check_record != old_check_record
                        assert unit.current_candidate_id in check_record
                    answer = deepcopy(fixture["receipts"]["451"]["answer"])
                    if unit.revision == 1 and failure_source == "verifier":
                        answer["findings"][0]["grade"] = "F"
                        answer["findings"][0]["reason"] = "The required behavior is absent."
                    compiled = compile_verification_decision(
                        run.projection,
                        node_id=node_id,
                        decision_request_id=f"verifier-request-{unit.revision}",
                        base_graph_position=len(run.events) - 1,
                        answer=answer,
                    )
                    assert compiled.verification_record is not None
                    assert compiled.verification_record.outcome == (
                        "failed" if unit.revision == 1 else "passed"
                    )
                    records = [
                        compiled.decision_record,
                        *compiled.semantic_records,
                        compiled.verification_record,
                    ]
                    payload = _callback_payload(
                        node_id,
                        lease,
                        len(run.events) - 1,
                        [
                            record.model_dump(mode="json", by_alias=True, exclude_none=True)
                            for record in records
                        ],
                    )
                else:
                    raise AssertionError(f"unexpected node leased during revision: {node_id}")
                result = run.command("submit_callback", payload)
                assert any(event.event_type == "callback_accepted" for event in result.events), (
                    result.events
                )
                if node_id == check and unit.revision == 1 and failure_source == "check":
                    assert next(iter(task_units_view(run.projection).values())).unit.revision == 1
                    assert node_states_view(run.projection)[check] == "submitted"
                if node_id == verifier and unit.revision == 1:
                    assert any(
                        event.event_type == "task_revision_opened" for event in result.events
                    )
                    fresh = input_bindings_for_node_view(run.projection, verifier)
                    assert "check_result_1" not in fresh
                    assert {port: fresh[port] for port in static_inputs} == static_inputs
                for member in (worker, verifier):
                    node = node_payload_view(run.projection, member)
                    assert node["reliable_plan_assignment_carrier"] == assignments[member]
                    assert node["runner_model_override"] == models[member]
            unit = next(iter(task_units_view(run.projection).values())).unit
            if unit.status == "closed":
                break
        assert unit.status == "closed" and unit.revision == 2
        assert len(selected) == 4
        replayed = build_projection(run.events)
        assert task_units_view(replayed) == task_units_view(run.projection)
        assert input_bindings_for_node_view(replayed, verifier) == input_bindings_for_node_view(
            run.projection, verifier
        )
        assert node_states_view(replayed)[worker] == "completed"
        assert node_states_view(replayed)[verifier] == "completed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reliable_verifier_failure_revises_with_fresh_check(tmp_path: Path) -> None:
    await _exercise_reliable_decision_revision(tmp_path, "verifier")


@pytest.mark.asyncio
async def test_reliable_check_failure_waits_for_verifier_then_revises(tmp_path: Path) -> None:
    await _exercise_reliable_decision_revision(tmp_path, "check")
