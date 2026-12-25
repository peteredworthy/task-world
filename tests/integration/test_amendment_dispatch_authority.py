"""No-start dispatch preserves the exact captured invalid horizon cause."""

from __future__ import annotations

from pathlib import Path
from collections.abc import Iterable
import subprocess
from typing import Any

import pytest
from sqlalchemy import select

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import GraphOutboxModel
from orchestrator.graph import (
    CheckResultRecord,
    EventEnvelope,
    GraphProjection,
    build_projection,
    compile_batch_decision,
    compile_correction_decision,
    FailureRecord,
    FakeClock,
    leases_view,
    node_payload_view,
    node_states_view,
    output_record_payloads_view,
)
from orchestrator.graph_runtime import (
    GraphDispatchExecutor,
    GraphEventStore,
    GraphMcpExecutionRegistry,
    OutboxDispatcher,
    frozen_evaluation_fixture,
)
from orchestrator.runners import AgentConfigError, seed_default_agents
from tests.integration.test_graph_decision_runtime import (
    _init_repo,
    _dispatch_named_decision_node,
    _DecisionRunner,
)
from tests.integration.test_discovery_path_submission_repair import _InjectedNativeDiscoveryRunner
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)
from tests.integration.test_amendment_dispatch_causality import (
    _incident,
    _load,
    _events,
)


pytestmark = pytest.mark.graph_qualification


class _MustNotStartFactory:
    def __init__(self) -> None:
        self.create_calls = 0

    def create_runner(self, _context: Any) -> Any:
        self.create_calls += 1
        raise AgentConfigError("scripted", "invalid horizon should refuse before runner selection")


class _RepairTransport(ScriptedJsonRpcTransport):
    def __init__(
        self, worktree: Path, *, outputs: dict[str, Any] | None = None, proof: bool = False
    ) -> None:
        self.worktree = worktree
        self.proof = proof
        self.outputs = outputs or {
            "decision": {
                "status": "ready",
                "summary": "Created the bounded candidate for independent checks.",
            }
        }
        super().__init__(
            _handshake_and(_tool_call(7, "submit", {"outputs": self.outputs}), _turn_completed())
        )

    async def recv(self) -> dict[str, Any]:
        message = await super().recv()
        if (
            message.get("method") == "item/tool/call"
            and self.outputs.get("decision", {}).get("status") == "ready"
        ):
            (self.worktree / "single.txt").write_bytes(b"single-ok\n")
            (self.worktree / "single.txt").chmod(0o644)
            if self.proof:
                (self.worktree / "proof.txt").write_bytes(b"approved\n")
        return message


async def _dispatch_check(
    controller: Any,
    sessions: Any,
    run_id: str,
    node_id: str,
    worktree: Path,
    artifacts: FilesystemArtifactStore,
) -> GraphDispatchExecutor:
    scheduled = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"base_snapshot_id": "repair-check-base", "max_grants": 1, "priorities": {node_id: 100}},
    )
    item = next(
        item
        for item in scheduled.outbox_items
        if item.kind == "agent_dispatch" and item.payload.get("node_id") == node_id
    )
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        _MustNotStartFactory(),
        worktree_path=worktree,
        artifact_store=artifacts,
    )
    await executor.dispatch(item)
    await executor.wait_for_all()
    return executor


async def test_captured_invalid_amendment_horizon_fails_causally_without_outbox_retry_or_start(
    tmp_path: Path,
) -> None:
    engine, sessions, controller = await _load(tmp_path, 358)
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    incident = _incident()
    run_id = incident["source_run_id"]
    node_id = incident["amendment_successor_node_id"]
    try:
        async with sessions() as session:
            await seed_default_agents(session)
            # The retained prefix records historical deliveries; acknowledge
            # those before testing the one newly scheduled delivery.
            for row in (await session.scalars(select(GraphOutboxModel))).all():
                row.status = "completed"
            await session.commit()
        scheduled = await controller.handle_command(
            run_id,
            358,
            "schedule_tick",
            {
                "base_snapshot_id": "invalid-amendment-base",
                "max_grants": 1,
                "priorities": {node_id: 100},
            },
        )
        assert any(item.kind == "agent_dispatch" for item in scheduled.outbox_items)
        projection = await controller.read_projection(run_id)
        lease = next(
            lease
            for lease in leases_view(projection).values()
            if lease.node_id == node_id and lease.state == "active"
        )
        factory = _MustNotStartFactory()
        executor = GraphDispatchExecutor(
            sessions,
            controller,
            factory,
            worktree_path=worktree,
            artifact_store=FilesystemArtifactStore(tmp_path / "artifacts"),
        )
        completed = await OutboxDispatcher(
            sessions, executor, FakeClock(), retry_jitter_seconds=0
        ).dispatch_pending(run_id=run_id, allowed_kinds=frozenset({"agent_dispatch"}))
        await executor.wait_for_all()
        final = await controller.read_projection(run_id)
        failures = [
            record
            for record in output_record_payloads_view(final).values()
            if isinstance(record, FailureRecord) and record.producer_node_id == node_id
        ]
        assert len(failures) == 1
        assert "successor horizon does not match the accepted plan" in str(failures[0].value)
        assert "runtime_execution_missing_no_callback" not in str(failures[0].value)
        assert factory.create_calls == 0
        assert len(completed) == 1 and completed[0].attempts == 1
        assert lease.execution_id is not None and not executor.is_running(lease.execution_id)
        async with sessions() as session:
            events = await GraphEventStore(session).read_run(run_id)
            unfinished_dispatches = (
                await session.scalars(
                    select(GraphOutboxModel).where(
                        GraphOutboxModel.kind == "agent_dispatch",
                        GraphOutboxModel.status.in_(["pending", "failed", "dispatching"]),
                    )
                )
            ).all()
        assert unfinished_dispatches == []
        assert not any(
            lease.node_id == node_id and lease.state == "active"
            for lease in leases_view(final).values()
        )
        assert not any(event.event_type == "agent_died" for event in events[358:])
        assert not any(event.event_type == "runner_started" for event in events[358:])
    finally:
        await engine.dispose()


def _verified_refinement_events() -> tuple[EventEnvelope, ...]:
    """The captured run up to its verified plan refinement, as today's compiler writes it.

    The capture predates the fix for its recovery planners' horizons. The exact
    plan, failed verification, passed check and accepted refinement stay as
    captured. Only the nodes the two decisions create are compiled again.
    """
    incident, captured = _incident(), _events()

    def created(ops: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {op["node"]["node_id"]: op["node"] for op in ops if op.get("op") == "create_node"}

    def rewrite(nodes: dict[str, dict[str, Any]], through: int) -> list[EventEnvelope]:
        return [
            event.model_copy(
                update={"payload": {**event.payload, **nodes[event.payload["node_id"]]}}
            )
            if event.event_type == "node_created" and event.payload.get("node_id") in nodes
            else event
            for event in captured[:through]
        ]

    def project(events: list[EventEnvelope]) -> GraphProjection:
        # A stored snapshot is read back without its default record version.
        read = [
            event.model_copy(
                update={
                    "payload": {k: v for k, v in event.payload.items() if k != "schema_version"}
                }
            )
            if event.payload.get("record_type") == "routine_snapshot"
            else event
            for event in events
        ]
        return build_projection(read)

    batch = compile_batch_decision(
        project(rewrite({}, 145)),
        node_id=incident["initial_successor_node_id"],
        decision_request_id=incident["initial_successor_request_id"],
        base_graph_position=145,
        answer=incident["proceed_answer"],
    )
    horizons = {
        node_id: {"planning_horizon": node["planning_horizon"]}
        for node_id, node in created(batch.ops).items()
        if node.get("role") == "gap_planner"
    }
    correction = compile_correction_decision(
        project(rewrite(horizons, 281)),
        node_id=incident["gap_node_id"],
        decision_request_id=captured[313].payload["value"]["decision_request_id"],
        base_graph_position=281,
        answer=incident["amendment_answer"],
    )
    events = rewrite(horizons | created(correction.ops), 358)
    (evidence,) = [
        {key: value for key, value in op.items() if key != "op"}
        for op in correction.ops
        if op.get("op") == "create_edge"
        and op["to_node_id"] == incident["amendment_successor_node_id"]
        and op["to_port"] == "verification_evidence"
    ]
    record_id = evidence["accepted_record_selector"]["record_id"]
    bound = {
        "edge_id": evidence["edge_id"],
        "to_node_id": evidence["to_node_id"],
        "to_port": "verification_evidence",
        "record_ids": [record_id],
        "bound_at_position": 360,
        "record_bound_positions": {record_id: 266},
    }
    for event_type, payload in (("edge_created", evidence), ("input_bound", bound)):
        events.append(
            events[-1].model_copy(
                update={
                    "event_id": f"derived-failed-evidence-{event_type}",
                    "position": len(events) + 1,
                    "event_type": event_type,
                    "payload": payload,
                }
            )
        )
    return tuple(events)


# Replays 360 captured events and dispatches four nodes, so the suite's default
# 30s budget fails it whenever workers share the CPU.
@pytest.mark.timeout(180)
async def test_verified_refinement_dispatches_rework_and_honestly_fails_wrong_checkout_assumption(
    tmp_path: Path,
) -> None:
    events = _verified_refinement_events()
    engine, sessions, controller = await _load(tmp_path, len(events), events=events)
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    (worktree / "README.md").unlink()
    specification = next(
        event.payload["value"]["dynamic_feature"]["feature_spec_content"]
        for event in events
        if event.payload.get("record_type") == "routine_snapshot"
    )
    for source in frozen_evaluation_fixture("single-batch").files:
        path = worktree / source.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(specification if source.path == "CASE_SPEC.md" else source.content)
    subprocess.run(["git", "-C", str(worktree), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(worktree), "commit", "-qm", "captured frozen input fixture"], check=True
    )
    incident = _incident()
    run_id = incident["source_run_id"]
    artifacts = FilesystemArtifactStore(tmp_path / "artifacts")
    registry = GraphMcpExecutionRegistry()
    try:
        async with sessions() as session:
            await seed_default_agents(session)
            await session.commit()
        amended = await controller.read_projection(run_id)
        successor = node_payload_view(amended, incident["amendment_successor_node_id"])
        assert successor is not None
        assert successor["accepted_plan_amendment_record_id"]
        assert successor["planning_horizon"] == 1
        assert successor["reliable_plan_remaining_horizons"] == 1
        await _dispatch_named_decision_node(
            controller=controller,
            sessions=sessions,
            run_id=run_id,
            node_id=successor["node_id"],
            worktree=worktree,
            artifacts=artifacts,
            registry=registry,
            runner_builder=lambda execution_id: _DecisionRunner(
                controller, sessions, artifacts, execution_id
            ),
        )
        final = await controller.read_projection(run_id)
        assert node_states_view(final)[successor["node_id"]] == "completed"
        worker_id = next(
            node_id
            for node_id in node_states_view(final)
            if (node_payload_view(final, node_id) or {}).get("semantic_stage") == "corrective_work"
            and (node_payload_view(final, node_id) or {}).get("kind") == "worker"
        )
        await _dispatch_named_decision_node(
            controller=controller,
            sessions=sessions,
            run_id=run_id,
            node_id=worker_id,
            worktree=worktree,
            artifacts=artifacts,
            registry=registry,
            runner_builder=lambda _execution_id: _InjectedNativeDiscoveryRunner(
                api_key=None, _transport=_RepairTransport(worktree), _environ={}
            ),
        )
        repaired = await controller.read_projection(run_id)
        check_ids = [
            node_id
            for node_id in node_states_view(repaired)
            if (node_payload_view(repaired, node_id) or {}).get("kind") == "check"
            and (node_payload_view(repaired, node_id) or {}).get("semantic_stage")
            == "corrective_work"
        ]
        for check_id in reversed(check_ids):
            await _dispatch_check(controller, sessions, run_id, check_id, worktree, artifacts)
        checked = await controller.read_projection(run_id)
        receipts = [
            record
            for record in output_record_payloads_view(checked).values()
            if isinstance(record, CheckResultRecord) and record.producer_node_id in check_ids
        ]
        assert len(receipts) == 2
        exact_check = incident["amendment_answer"]["amendment"]["refinements"][0]["checks"][0][
            "command_definition"
        ]["cmd"]
        inspection = next(record for record in receipts if record.value.command_text == exact_check)
        assert inspection.value.status == "failed"
        assert "orchestrator-check-snapshot" in inspection.value.environment_policy["cwd"]
        assert (
            next(record for record in receipts if record is not inspection).value.status == "passed"
        )
        assert not any(
            node_states_view(checked)[node_id] == "completed"
            and (node_payload_view(checked, node_id) or {}).get("semantic_stage") == "final_audit"
            for node_id in node_states_view(checked)
        )
    finally:
        await engine.dispose()
