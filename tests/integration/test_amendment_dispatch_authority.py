"""No-start dispatch preserves the exact captured invalid horizon cause."""

from __future__ import annotations

from pathlib import Path
from collections.abc import Callable
from copy import deepcopy
import subprocess
import sys
import json
from time import perf_counter
from typing import Any

import pytest
from sqlalchemy import select

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.db import GraphOutboxModel, create_engine, create_session_factory, init_db
from orchestrator.graph import (
    CandidateRecord,
    CheckResultRecord,
    VerificationReportRecord,
    run_state,
    FailureRecord,
    FakeClock,
    SequentialIdGenerator,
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
    OutboxItem,
    frozen_evaluation_fixture,
    GraphController,
    StaticGraphAgentFactory,
)
from orchestrator.config import AgentRunnerType, RunStatus
from orchestrator.state import Run
from orchestrator.workflow import GraphRunFinalizer
from orchestrator.runners import AgentConfigError, seed_default_agents
from tests.integration.ordinary_amendment_proof import OrdinaryNativeAmendmentProof
from tests.integration.test_graph_decision_runtime import (
    _init_repo,
    _dispatch_named_decision_node,
    _DecisionRunner,
    _PlanVerifierRunner,
    _wait_for_decision_node_state,
)
from tests.integration.test_discovery_path_submission_repair import _InjectedNativeDiscoveryRunner
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)
from tests.run_metadata_fixtures import persist_run_fixture
from tests.integration.test_amendment_dispatch_causality import (
    _incident,
    _load,
    _events,
    _generated_gap_nodes,
)
from tests.unit.test_initial_planning_decision import _durable_initial_events


pytestmark = pytest.mark.graph_qualification


class _MustNotStartFactory:
    def __init__(self) -> None:
        self.create_calls = 0

    def create_runner(self, _context: Any) -> Any:
        self.create_calls += 1
        raise AgentConfigError("scripted", "invalid horizon should refuse before runner selection")


async def _assert_run_outbox_drained(sessions: Any, run_id: str) -> None:
    async with sessions() as session:
        pending = list(
            await session.scalars(
                select(GraphOutboxModel).where(
                    GraphOutboxModel.run_id == run_id,
                    GraphOutboxModel.status != "completed",
                )
            )
        )
    assert not pending, [(row.outbox_id, row.kind, row.status, row.attempts) for row in pending]


async def _drain_owned_phase_outbox(
    dispatcher: OutboxDispatcher,
    executor: GraphDispatchExecutor,
    sessions: Any,
    run_id: str,
) -> list[OutboxItem]:
    delivered: list[OutboxItem] = []
    for _ in range(20):
        batch = await dispatcher.dispatch_pending(run_id=run_id)
        delivered.extend(batch)
        await executor.wait_for_all()
        async with sessions() as session:
            pending = list(
                await session.scalars(
                    select(GraphOutboxModel).where(
                        GraphOutboxModel.run_id == run_id,
                        GraphOutboxModel.status != "completed",
                    )
                )
            )
        if not pending:
            return delivered
        assert batch, [(row.kind, row.status, row.last_error) for row in pending]
    pytest.fail("Owned phase effects did not drain within twenty bounded dispatcher batches")


async def _dispatch_ordinary_phase(
    controller: GraphController,
    sessions: Any,
    run_id: str,
    node_id: str,
    worktree: Path,
    artifacts: FilesystemArtifactStore,
    registry: GraphMcpExecutionRegistry | None = None,
    *,
    runner_builder: Callable[[str], Any] | None = None,
    scheduled_item: OutboxItem | None = None,
) -> None:
    """Deliver and settle one full fresh-scenario phase through the actual outbox."""
    started = perf_counter()
    if scheduled_item is None:
        scheduled = await controller.handle_command(
            run_id,
            await controller.current_position(run_id),
            "schedule_tick",
            {
                "base_snapshot_id": "ordinary-phase-base",
                "max_grants": 1,
                "priorities": {node_id: 100},
            },
        )
        scheduled_item = next(
            item
            for item in scheduled.outbox_items
            if item.kind == "agent_dispatch" and item.payload.get("node_id") == node_id
        )
    projection = await controller.read_projection(run_id)
    lease = next(
        lease
        for lease in leases_view(projection).values()
        if lease.node_id == node_id and lease.state == "active"
    )
    assert lease.execution_id is not None
    if runner_builder is None:
        factory = _MustNotStartFactory()
    else:
        runner = runner_builder(lease.execution_id)

        def build_runner(
            _runner_type: AgentRunnerType,
            _runner_config: dict[str, Any],
            *,
            run_id: str,
            phase: str,
        ) -> Any:
            del run_id, phase
            return runner

        factory = StaticGraphAgentFactory(AgentRunnerType.CODEX_SERVER, runner_builder=build_runner)
    executor = GraphDispatchExecutor(
        sessions,
        controller,
        factory,
        worktree_path=worktree,
        artifact_store=artifacts,
        graph_mcp_registry=registry,
        base_url="http://localhost:8000",
    )
    delivered = await _drain_owned_phase_outbox(
        OutboxDispatcher(sessions, executor, FakeClock(), retry_jitter_seconds=0),
        executor,
        sessions,
        run_id,
    )
    exact = [item for item in delivered if item.event_id == scheduled_item.event_id]
    assert len(exact) == 1 and exact[0].attempts == 1
    assert exact[0].kind == "agent_dispatch" and exact[0].payload["node_id"] == node_id
    if runner_builder is not None:
        await _wait_for_decision_node_state(
            executor,
            controller,
            run_id=run_id,
            node_id=node_id,
            execution_id=lease.execution_id,
        )
    else:
        finished = await controller.read_projection(run_id)
        assert node_states_view(finished)[node_id] == "completed"
        assert not any(
            item.state == "active" and item.node_id == node_id
            for item in leases_view(finished).values()
        )
    await _assert_run_outbox_drained(sessions, run_id)
    with (worktree.parent / "owned-phase-delivery.jsonl").open("a") as receipt:
        receipt.write(
            json.dumps(
                {
                    "node_id": node_id,
                    "execution_id": lease.execution_id,
                    "graph_position": await controller.current_position(run_id),
                    "seconds": perf_counter() - started,
                    "delivered": [
                        {"event_id": item.event_id, "kind": item.kind, "attempts": item.attempts}
                        for item in delivered
                    ],
                    "undelivered_rows": 0,
                }
            )
            + "\n"
        )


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


# About 20 s alone: it replays a 273-event incident and dispatches four nodes
# and two checks through git. Under a full parallel run that can pass the
# 30 s default, so it carries its own limit, as its slow sibling below does.
@pytest.mark.timeout(120)
async def test_captured_refinement_dispatches_rework_and_honestly_fails_wrong_checkout_assumption(
    tmp_path: Path,
) -> None:
    generation = tmp_path / "generation"
    generation.mkdir()
    generated = await _generated_gap_nodes(generation)
    # This is a new disposable scenario: only recovery metadata comes from the
    # current production horizon constructor. The exact retained plan, failed
    # verification, passed check and accepted additive refinement stay intact.
    events = []
    for event in _events()[:273]:
        payload = deepcopy(event.payload)
        if event.event_type == "node_created" and payload.get("node_id") in generated:
            payload["planning_horizon"] = generated[payload["node_id"]].get("planning_horizon")
        events.append(event.model_copy(update={"payload": payload}))
    engine, sessions, controller = await _load(tmp_path, 273, events=tuple(events))
    worktree = tmp_path / "worktree"
    _init_repo(worktree)
    (worktree / "README.md").unlink()
    for source in frozen_evaluation_fixture("single-batch").files:
        path = worktree / source.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            next(
                event.payload["value"]["dynamic_feature"]["feature_spec_content"]
                for event in _events()
                if event.payload.get("record_type") == "routine_snapshot"
            )
            if source.path == "CASE_SPEC.md"
            else source.content
        )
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
        await _dispatch_named_decision_node(
            controller=controller,
            sessions=sessions,
            run_id=run_id,
            node_id=incident["gap_node_id"],
            worktree=worktree,
            artifacts=artifacts,
            registry=registry,
            runner_builder=lambda execution_id: _DecisionRunner(
                controller,
                sessions,
                artifacts,
                execution_id,
                arguments={"outputs": {"decision": incident["amendment_answer"]}},
            ),
        )
        amended = await controller.read_projection(run_id)
        amendment = next(
            record
            for record in output_record_payloads_view(amended).values()
            if record.record_type == "semantic_artifact"
            and record.producer_node_id == incident["gap_node_id"]
        )
        created = [
            node_payload_view(amended, node_id)
            for node_id in node_states_view(amended)
            if (node_payload_view(amended, node_id) or {}).get("accepted_plan_amendment_record_id")
            == amendment.record_id
        ]
        verifier = next(node for node in created if node is not None and node["kind"] == "verifier")
        successor = next(node for node in created if node is not None and node["kind"] == "planner")
        assert successor["planning_horizon"] == 1
        assert successor["reliable_plan_remaining_horizons"] == 1
        await _dispatch_named_decision_node(
            controller=controller,
            sessions=sessions,
            run_id=run_id,
            node_id=verifier["node_id"],
            worktree=worktree,
            artifacts=artifacts,
            registry=registry,
            runner_builder=lambda _execution_id: _PlanVerifierRunner(
                "A", AgentRunnerType.CODEX_SERVER
            ),
        )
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


async def _finish_ordinary_rework(
    controller: Any,
    sessions: Any,
    run_id: str,
    worktree: Path,
    artifacts: FilesystemArtifactStore,
    registry: GraphMcpExecutionRegistry,
    *,
    corrective_verifier_builder: Callable[[str], Any] | None = None,
) -> None:
    final = await controller.read_projection(run_id)
    worker_id = next(
        node_id
        for node_id in node_states_view(final)
        if (node_payload_view(final, node_id) or {}).get("semantic_stage") == "corrective_work"
        and (node_payload_view(final, node_id) or {}).get("kind") == "worker"
    )
    await _dispatch_ordinary_phase(
        controller=controller,
        sessions=sessions,
        run_id=run_id,
        node_id=worker_id,
        worktree=worktree,
        artifacts=artifacts,
        registry=registry,
        runner_builder=lambda _execution_id: _InjectedNativeDiscoveryRunner(
            api_key=None, _transport=_RepairTransport(worktree, proof=True), _environ={}
        ),
    )
    repaired = await controller.read_projection(run_id)
    candidate = next(
        record
        for record in output_record_payloads_view(repaired).values()
        if isinstance(record, CandidateRecord) and record.producer_node_id == worker_id
    )
    assert candidate.record_id != "candidate-single"
    failure_id = (node_payload_view(final, worker_id) or {})["failed_verification_record_id"]
    original_failure = output_record_payloads_view(final)[failure_id]
    assert isinstance(original_failure, VerificationReportRecord)
    assert (
        candidate.supersedes_task_region_id
        == (node_payload_view(final, original_failure.producer_node_id) or {})["task_region_id"]
    )
    check_ids = [
        node_id
        for node_id in node_states_view(repaired)
        if (node_payload_view(repaired, node_id) or {}).get("kind") == "check"
        and (node_payload_view(repaired, node_id) or {}).get("semantic_stage") == "corrective_work"
    ]
    for check_id in reversed(check_ids):
        await _dispatch_ordinary_phase(
            controller, sessions, run_id, check_id, worktree, artifacts, registry
        )
    checked = await controller.read_projection(run_id)
    receipts = [
        record
        for record in output_record_payloads_view(checked).values()
        if isinstance(record, CheckResultRecord) and record.producer_node_id in check_ids
    ]
    assert len(receipts) == 2 and all(record.value.status == "passed" for record in receipts)
    batch_verifier = next(
        node_id
        for node_id in node_states_view(checked)
        if (node_payload_view(checked, node_id) or {}).get("kind") == "verifier"
        and (node_payload_view(checked, node_id) or {}).get("semantic_stage") == "corrective_work"
    )
    await _dispatch_ordinary_phase(
        controller=controller,
        sessions=sessions,
        run_id=run_id,
        node_id=batch_verifier,
        worktree=worktree,
        artifacts=artifacts,
        registry=registry,
        runner_builder=corrective_verifier_builder
        or (lambda _execution_id: _PlanVerifierRunner("A", AgentRunnerType.CODEX_SERVER)),
    )
    after_batch = await controller.read_projection(run_id)
    acceptance_id = next(
        node_id
        for node_id in node_states_view(after_batch)
        if node_states_view(after_batch)[node_id] == "planned"
        and (node_payload_view(after_batch, node_id) or {}).get("semantic_stage")
        == "final_acceptance"
    )
    await _dispatch_ordinary_phase(
        controller, sessions, run_id, acceptance_id, worktree, artifacts, registry
    )
    after_acceptance = await controller.read_projection(run_id)
    audit_id = next(
        node_id
        for node_id in node_states_view(after_acceptance)
        if node_states_view(after_acceptance)[node_id] == "planned"
        and (node_payload_view(after_acceptance, node_id) or {}).get("semantic_stage")
        == "final_audit"
    )
    await _dispatch_ordinary_phase(
        controller=controller,
        sessions=sessions,
        run_id=run_id,
        node_id=audit_id,
        worktree=worktree,
        artifacts=artifacts,
        registry=registry,
        runner_builder=lambda _execution_id: _PlanVerifierRunner("A", AgentRunnerType.CODEX_SERVER),
    )
    scheduled_final = await controller.handle_command(
        run_id,
        await controller.current_position(run_id),
        "schedule_tick",
        {"base_snapshot_id": "repair-final-base", "max_grants": 1},
    )
    async with sessions() as session:
        await persist_run_fixture(
            session,
            Run(
                id=run_id,
                repo_name="captured-repair-proof",
                routine_id="dynamic-graph-feature",
                status=RunStatus.ACTIVE,
                agent_runner_type=AgentRunnerType.CODEX_SERVER,
                worktree_path=str(worktree),
            ),
        )
        await session.commit()
    await GraphRunFinalizer(sessions).ensure_receipt(run_id)
    final_item = next(
        item for item in scheduled_final.outbox_items if item.kind == "agent_dispatch"
    )
    await _dispatch_ordinary_phase(
        controller,
        sessions,
        run_id,
        final_item.payload["node_id"],
        worktree,
        artifacts,
        registry,
        scheduled_item=final_item,
    )
    completion = await controller.handle_command(
        run_id, await controller.current_position(run_id), "complete"
    )
    assert not any(event.event_type == "command_rejected" for event in completion.events), (
        completion.events
    )
    completed = await controller.read_projection(run_id)
    assert run_state(completed) == "completed"
    assert not any(lease.state == "active" for lease in leases_view(completed).values())
    head_tree = subprocess.run(
        ["git", "-C", str(worktree), "rev-parse", "HEAD:single.txt"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert head_tree
    assert (worktree / "single.txt").read_bytes() == b"single-ok\n"


async def _exercise_ordinary_task_verified_amendment_rework(
    tmp_path: Path,
    *,
    corrective_verifier_builder: Callable[[str], Any] | None = None,
) -> None:
    """Fresh ordinary task permits amendments; this is not frozen-case qualification."""
    snapshot = next(
        event.payload["value"]["dynamic_feature"]
        for event in _events()
        if event.payload.get("record_type") == "routine_snapshot"
    )
    protected = snapshot["required_batch_commands"]["single"]
    ordinary = "Create single.txt containing exactly single-ok followed by LF and proof.txt containing exactly approved followed by LF. Both outputs must be ordinary non-executable mode0644 UTF-8 files. Preserve every committed input, including CASE_SPEC.md as protected check fixture data. ORDINARY_TASK.md is this task's authority. Verified amendments and bounded corrections are permitted. The verifier must independently inspect both outputs; a passing protected command alone cannot prove proof.txt."
    worktree = tmp_path / "ordinary-worktree"
    _init_repo(worktree)
    (worktree / "README.md").unlink()
    (worktree / "CASE_SPEC.md").write_text(snapshot["feature_spec_content"])
    (worktree / "ORDINARY_TASK.md").write_text(ordinary)
    subprocess.run(["git", "-C", str(worktree), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(worktree), "commit", "-qm", "ordinary task inputs"], check=True
    )
    engine = create_engine(tmp_path / "ordinary.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    controller = GraphController(
        sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
    )
    run_id = "ordinary-verified-amendment-rework"
    artifacts = FilesystemArtifactStore(tmp_path / "ordinary-artifacts")
    registry = GraphMcpExecutionRegistry()

    async def node(stage: str, kind: str) -> str:
        projection = await controller.read_projection(run_id)
        return next(
            node_id
            for node_id in node_states_view(projection)
            if node_states_view(projection)[node_id] == "planned"
            and (node_payload_view(projection, node_id) or {}).get("semantic_stage") == stage
            and (node_payload_view(projection, node_id) or {}).get("kind") == kind
        )

    async def dispatch(node_id: str, runner_builder: Any) -> None:
        await _dispatch_ordinary_phase(
            controller=controller,
            sessions=sessions,
            run_id=run_id,
            node_id=node_id,
            worktree=worktree,
            artifacts=artifacts,
            registry=registry,
            runner_builder=runner_builder,
        )
        await _assert_run_outbox_drained(sessions, run_id)

    async def decision(node_id: str, answer: dict[str, Any]) -> None:
        await dispatch(
            node_id,
            lambda execution_id: _DecisionRunner(
                controller,
                sessions,
                artifacts,
                execution_id,
                arguments={"outputs": {"decision": answer}},
            ),
        )

    try:
        async with sessions() as session:
            await seed_default_agents(session)
            await session.commit()
        seed = [
            event.model_copy(
                update={"run_id": run_id, "payload": {**event.payload, "run_id": run_id}}
            )
            for event in _durable_initial_events(
                feature_spec_path="ORDINARY_TASK.md",
                extra_run_config={
                    "feature_spec_content": ordinary,
                    "hidden_oracle_command": snapshot["hidden_oracle_command"],
                    "acceptance_command": snapshot["acceptance_command"],
                    "required_batch_commands": {"single": protected},
                },
            )
        ]
        await controller.handle_command(run_id, 0, "seed_compiled_events", {"events": seed})
        for command in ("accept_run", "start"):
            await controller.handle_command(
                run_id, await controller.current_position(run_id), command
            )
        await decision(
            "planner-plan",
            {
                "questions": [],
                "rationale": "The ordinary task fully specifies both outputs and permits verified amendments.",
                "paths_to_inspect": ["ORDINARY_TASK.md"],
            },
        )
        plan = {
            "summary": "Implement both declared ordinary outputs; verification must independently establish proof.txt.",
            "batches": [
                {
                    "key": "single",
                    "objective": "Create the exact single output and independent proof output.",
                    "scope": ["single.txt", "proof.txt"],
                    "requirements": ["r1"],
                    "acceptance": [
                        "single.txt contains exactly single-ok followed by LF.",
                        "proof.txt contains exactly approved followed by LF.",
                        "Both outputs are regular mode0644 UTF-8 files; committed inputs remain unchanged.",
                    ],
                    "checks": [
                        {
                            "name": "existing protected batch check",
                            "command_definition": {"cmd": protected},
                        }
                    ],
                    "review_points": [
                        "Inspect proof.txt independently; protected command success alone is insufficient."
                    ],
                }
            ],
        }
        await dispatch(
            await node("discovery", "worker"),
            lambda _execution_id: _InjectedNativeDiscoveryRunner(
                api_key=None,
                _transport=_RepairTransport(worktree, outputs={"semantic_artifact": plan}),
                _environ={},
            ),
        )
        await dispatch(
            await node("plan_verification", "verifier"),
            lambda _execution_id: _PlanVerifierRunner("A", AgentRunnerType.CODEX_SERVER),
        )
        await decision(
            await node("successor_planning", "planner"),
            {
                "disposition": "proceed",
                "implementation_notes": "Create both outputs within the declared scope.",
            },
        )
        await dispatch(
            await node("effectful_batch", "worker"),
            lambda _execution_id: _InjectedNativeDiscoveryRunner(
                api_key=None, _transport=_RepairTransport(worktree), _environ={}
            ),
        )
        assert not (worktree / "proof.txt").exists()
        await _dispatch_ordinary_phase(
            controller,
            sessions,
            run_id,
            await node("effectful_batch", "check"),
            worktree,
            artifacts,
            registry,
        )
        checked = await controller.read_projection(run_id)
        assert any(
            isinstance(record, CheckResultRecord) and record.value.status == "passed"
            for record in output_record_payloads_view(checked).values()
        )
        await dispatch(
            await node("effectful_batch", "verifier"),
            lambda _execution_id: _PlanVerifierRunner("F", AgentRunnerType.CODEX_SERVER),
        )
        failed = await controller.read_projection(run_id)
        gap_id = next(
            node_id
            for node_id in node_states_view(failed)
            if str(node_id).startswith("planner-gap-batch-")
        )
        portable = "\n".join(
            [
                "from pathlib import Path",
                "import os, stat",
                "expected = {'single.txt': b'single-ok\\n', 'proof.txt': b'approved\\n'}",
                "for path, expected_bytes in expected.items():",
                "    mode = os.stat(path, follow_symlinks=False).st_mode",
                "    assert stat.S_ISREG(mode), path",
                "    assert stat.S_IMODE(mode) == 0o644, path",
                "    assert Path(path).read_bytes() == expected_bytes, path",
                "print('independent bytes and modes passed')",
            ]
        )
        await decision(
            gap_id,
            {
                "disposition": "plan_revision",
                "reason": "Add executable independent proof inspection within the same declared output scope.",
                "amendment": {
                    "refinements": [
                        {
                            "batch": "single",
                            "checks": [
                                {
                                    "name": "portable independent output inspection",
                                    "command_definition": {
                                        "argv": [sys.executable, "-I", "-c", portable]
                                    },
                                }
                            ],
                            "review_points": [
                                "Require the independent output check and exact existing protected command to pass."
                            ],
                        }
                    ]
                },
            },
        )
        await dispatch(
            await node("plan_verification", "verifier"),
            lambda _execution_id: _PlanVerifierRunner("A", AgentRunnerType.CODEX_SERVER),
        )
        await decision(
            await node("successor_planning", "planner"),
            {
                "disposition": "proceed",
                "implementation_notes": "Repair the exact failed ordinary batch using its verified added inspection.",
            },
        )
        await _finish_ordinary_rework(
            controller,
            sessions,
            run_id,
            worktree,
            artifacts,
            registry,
            corrective_verifier_builder=corrective_verifier_builder,
        )
        assert (worktree / "proof.txt").read_bytes() == b"approved\n"
    finally:
        await engine.dispose()


@pytest.mark.slow
@pytest.mark.xdist_group("ordinary_native_amendment_proof")
@pytest.mark.timeout(300)
async def test_ordinary_task_verified_amendment_rework_completes_checks_audit_and_commit(
    ordinary_native_amendment_proof: OrdinaryNativeAmendmentProof,
) -> None:
    proof = ordinary_native_amendment_proof
    assert proof.evidence_id.startswith("sha256:")
    assert proof.run_state == "completed"
    assert len(proof.phases) == 17
    assert len(proof.commit_sha) == 40
    assert all(phase.undelivered_rows == 0 for phase in proof.phases)
    assert all(item.attempts == 1 for phase in proof.phases for item in phase.delivered)
    assert {output.path: output.content for output in proof.outputs} == {
        "single.txt": b"single-ok\n",
        "proof.txt": b"approved\n",
    }
    assert all(len(output.git_blob) == 40 for output in proof.outputs)
