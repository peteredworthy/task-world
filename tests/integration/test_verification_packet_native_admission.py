"""Captured failure packets traverse the actual native consumer and graph callback."""

import json
from pathlib import Path

import pytest

from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    compile_verification_decision,
    decision_submission_schema_for_node,
    leases_view,
    output_record_payloads_view,
    resolve_verification_decision_context,
)
from orchestrator.graph_runtime import GraphController, GraphEventStore, render_graph_node_prompt
from orchestrator.graph_runtime.dispatch import _submission_contract
from orchestrator.runners import CodexServerAgent, ExecutionContext
from tests.integration.test_codex_dynamic_tool_receipts import (
    ScriptedJsonRpcTransport,
    _handshake_and,
    _tool_call,
    _turn_completed,
)
from tests.unit.test_packet_repair_native import expand_fact_references, native_context


pytestmark = pytest.mark.graph_qualification


async def test_full_verification_packet_reaches_native_turn_and_accepted_controller_callback(
    tmp_path: Path,
) -> None:
    prefix = 458
    context = native_context(prefix)
    resolved = resolve_verification_decision_context(context.graph_projection, context.node_id)
    answer = {
        "findings": [
            {
                "obligation": item.alias,
                "grade": "A",
                "reason": "Deterministic native consumer proof; no model correctness claim.",
                "evidence": list(resolved.evidence_aliases),
            }
            for item in resolved.obligation_table
        ]
    }
    transport = ScriptedJsonRpcTransport(
        _handshake_and(
            _tool_call(10, "submit", {"outputs": {"decision": answer}}), _turn_completed()
        )
    )
    submitted = []

    async def checklist(*_args):
        return None

    async def submit(invocation):
        submitted.append(invocation)

    result = await CodexServerAgent(api_key=None, _transport=transport, _environ={}).execute(
        context=ExecutionContext(
            run_id=context.run_id,
            execution_id=context.execution_id,
            task_id=context.node_id,
            working_dir=str(tmp_path),
            prompt=render_graph_node_prompt(context),
            requirements=[],
            node_kind=context.node_kind,
            node_role=context.node_role,
            submission_contract=_submission_contract(context),
        ),
        on_checklist_update=checklist,
        on_submit=submit,
    )
    assert result.success and len(submitted) == 1
    assert any(item.get("method") == "thread/start" for item in transport.sent)
    turn = next(item for item in transport.sent if item.get("method") == "turn/start")
    native = "\n".join(item["text"] for item in turn["params"]["input"] if item["type"] == "text")
    marker = "decision packet:\n"
    native_packet = native[native.lower().index(marker) + len(marker) :]
    packet, offset = json.JSONDecoder().raw_decode(native_packet)
    assert offset <= 36_000
    assert packet["answer_schema"] == decision_submission_schema_for_node(
        context.graph_projection, context.node_id
    )
    restored = expand_fact_references(packet["bound_evidence"])
    protected = resolved.protected_question_context()
    for key in (
        "obligations",
        "mandatory_check_receipts",
        "candidate_inspections",
        "execution_boundaries",
    ):
        assert json.dumps(restored[key], sort_keys=True) == json.dumps(
            protected[key], sort_keys=True
        )
    delivered = submitted[0].arguments
    assert delivered["outputs"]["decision"] == answer
    compiled = compile_verification_decision(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id=f"native-packet-admission-{prefix}",
        base_graph_position=context.graph_position,
        answer=delivered["outputs"]["decision"],
    )
    engine = create_engine(tmp_path / "native-callback.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await GraphEventStore(session).append_events(context.run_id, 0, context.graph_events)
            await session.commit()
        controller = GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        )
        start = await controller.handle_command(
            context.run_id,
            context.graph_position,
            "acknowledge_start",
            {
                "node_id": context.node_id,
                "execution_id": context.execution_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
            },
        )
        lease = leases_view(await controller.read_projection(context.run_id))[context.lease_id]
        accepted = await controller.handle_command(
            context.run_id,
            start.projection_position,
            "submit_callback",
            {
                "node_id": context.node_id,
                "execution_id": context.execution_id,
                "lease_id": context.lease_id,
                "lease_generation": context.lease_generation,
                "base_snapshot_id": lease.base_snapshot_id,
                "observed_graph_position": start.projection_position,
                "idempotency_key": f"native-packet-admission-{prefix}",
                "payload": {
                    "output_records": [
                        compiled.decision_record.model_dump(mode="json"),
                        *(record.model_dump(mode="json") for record in compiled.semantic_records),
                        compiled.verification_record.model_dump(mode="json"),
                    ]
                },
            },
        )
        assert accepted.events[0].event_type == "callback_accepted"
        record = output_record_payloads_view(await controller.read_projection(context.run_id))[
            compiled.verification_record.record_id
        ]
        assert record.value == compiled.verification_record.value
    finally:
        await engine.dispose()
