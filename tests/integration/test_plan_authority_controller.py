"""Controller-produced selection, persistent readback and final-gate parity."""

import json
from pathlib import Path

import pytest

from orchestrator.artifacts import FilesystemArtifactStore
from orchestrator.config import RoutineConfig, SemanticArtifactSchemaConfig, StepConfig, TaskConfig
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph import (
    FakeClock,
    PatchCommandContext,
    SequentialIdGenerator,
    accepted_declared_batch_ids,
    classify_write_worker_semantics,
    compile_routine,
    output_record_payloads_view,
    input_bindings_view,
)
from orchestrator.graph_runtime import GraphController


async def scenario(
    root: Path, name: str, role: str, carrier: str, key: str = "batch_id", selected: bool = True
) -> dict:
    schema_id = "implementation-plan" if role == "implementation_plan" else "benchmark-observations"
    routine = RoutineConfig(
        id="semantic-probe",
        name="Semantic probe",
        semantic_artifact_schemas=[
            SemanticArtifactSchemaConfig(
                schema_id=schema_id,
                version=1,
                semantic_role=role,
                json_schema={"type": "object", "properties": {"batches": {"type": "array"}}},
            )
        ],
        steps=[StepConfig(id="S1", title="Work", tasks=[TaskConfig(id="T1", title="Do")])],
    )
    engine = create_engine(root / f"{name}.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    artifacts = FilesystemArtifactStore(root / f"{name}-artifacts")
    clock, ids = FakeClock(), SequentialIdGenerator()
    controller = GraphController(
        sessions, clock, ids, auto_dispatch=False, artifact_store=artifacts
    )
    try:
        compiled = compile_routine(routine, clock, ids, run_id=name)
        compiled = [
            item.model_copy(
                update={
                    "payload": {
                        **item.payload,
                        "outputs": [
                            *item.payload["outputs"],
                            {
                                "port": "semantic_artifact",
                                "direction": "output",
                                "schema": "SemanticArtifact",
                                "record_layers": ["graph_record"],
                            },
                        ],
                    }
                }
            )
            if item.event_type == "node_created" and item.payload.get("kind") == "worker"
            else item
            for item in compiled
        ]
        worker_id = next(
            item.payload["node_id"]
            for item in compiled
            if item.event_type == "node_created" and item.payload.get("kind") == "worker"
        )
        verifier_id = "plan-verifier"
        if selected:
            node_template = next(item for item in compiled if item.event_type == "node_created")
            compiled.append(
                node_template.model_copy(
                    update={
                        "event_id": "plan-verifier-node",
                        "payload": {
                            "node_id": verifier_id,
                            "kind": "verifier",
                            "role": "verifier",
                            "state": "planned",
                            "semantic_stage": "plan_verification",
                            "semantic_schema_id": schema_id,
                            "semantic_schema_version": 1,
                            "inputs": [
                                {
                                    "port": "semantic_artifact",
                                    "direction": "input",
                                    "schema": "SemanticArtifact",
                                    "record_layers": ["graph_record"],
                                    "required": True,
                                }
                            ],
                            "outputs": [
                                {
                                    "port": "verification_report",
                                    "direction": "output",
                                    "schema": "VerificationReport",
                                    "record_layers": ["verification"],
                                }
                            ],
                        },
                    }
                )
            )
            edge_template = next(item for item in compiled if item.event_type == "edge_created")
            compiled.append(
                edge_template.model_copy(
                    update={
                        "event_id": "plan-selection-edge",
                        "payload": {
                            "edge_id": "plan-selection",
                            "from_node_id": worker_id,
                            "from_port": "semantic_artifact",
                            "to_node_id": verifier_id,
                            "to_port": "semantic_artifact",
                            "required": True,
                            "dependency_type": "input_binding",
                            "accepted_record_selector": {
                                "record_type": "semantic_artifact",
                                "schema": "SemanticArtifact",
                                "semantic_schema_id": schema_id,
                                "semantic_schema_version": 1,
                            },
                        },
                    }
                )
            )
        result = await controller.handle_command(
            name, 0, "seed_compiled_events", {"events": compiled}
        )
        for command in ("accept_run", "start"):
            result = await controller.handle_command(name, result.projection_position, command)
        result = await controller.handle_command(
            name,
            result.projection_position,
            "schedule_tick",
            {"max_grants": 1, "lease_seconds": 60},
        )
        lease = next(item.payload for item in result.events if item.event_type == "lease_granted")
        node_id = str(lease["node_id"])
        result = await controller.handle_command(
            name,
            result.projection_position,
            "acknowledge_start",
            {
                "node_id": node_id,
                "lease_id": lease["lease_id"],
                "lease_generation": lease["generation"],
                "execution_id": lease["execution_id"],
            },
        )
        before = await controller.read_projection(name)
        unrelated = {
            "node_id": "unrelated-worker",
            "kind": "worker",
            "role": "implementer",
            "state": "planned",
            "objective": "An independent ordinary task",
            "access_mode": "write",
            "effect_contract": "effectful_write",
            "acceptance": ["Independent task is done"],
        }
        before_class = classify_write_worker_semantics(
            "unrelated-worker", unrelated, before, edges=[]
        )
        result = await controller.handle_command(
            name,
            result.projection_position,
            "submit_patch",
            {
                "patch_id": "gate-patch",
                "base_graph_position": result.projection_position,
                "ops": [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "probe-gate",
                            "kind": "final_gate",
                            "role": "final_gate",
                            "state": "planned",
                            "declared_batch_ids": [],
                        },
                    }
                ],
            },
            context=PatchCommandContext(
                run_id=name,
                current_graph_position=result.projection_position,
                proposed_by_node_id="operator",
                actor_role="human",
            ),
        )
        assert any(item.event_type == "graph_patch_accepted" for item in result.events), (
            result.events
        )
        value = {
            "semantic_role": role,
            "schema_id": schema_id,
            "schema_version": 1,
            "authority_status": "accepted",
            "provenance": {"source": "worker"},
        }
        content = (
            {"batches": [{key: "batch-1"}]} if carrier != "no-batches" else {"observations": []}
        )
        if carrier == "reference":
            ref = await artifacts.put(
                json.dumps(content).encode(), media_type="application/json", encoding="utf-8"
            )
            value["artifact_ref"] = ref.model_dump(mode="json")
        else:
            value["content"] = content
        record = {
            "record_id": "accepted-artifact",
            "record_kind": "graph_record",
            "record_type": "semantic_artifact",
            "schema_version": 1,
            "producer_node_id": node_id,
            "producer_port": "semantic_artifact",
            "port": "semantic_artifact",
            "schema": "SemanticArtifact",
            "value": value,
        }
        result = await controller.handle_command(
            name,
            result.projection_position,
            "submit_callback",
            {
                "node_id": node_id,
                "execution_id": lease["execution_id"],
                "lease_id": lease["lease_id"],
                "lease_generation": lease["generation"],
                "base_snapshot_id": lease["base_snapshot_id"],
                "observed_graph_position": result.projection_position,
                "idempotency_key": "callback-artifact",
                "payload_hash": "probe-hash",
                "payload": {"output_records": [record]},
                "complete_node": False,
            },
        )
        callback_events = [
            {"type": item.event_type, "reason": item.payload.get("reason")}
            for item in result.events
        ]
        assert any(item.event_type == "callback_accepted" for item in result.events), (
            callback_events
        )
        # Reconstruct a new controller/session: do not depend on in-memory state.
        controller = GraphController(
            sessions, clock, ids, auto_dispatch=False, artifact_store=artifacts
        )
        projection = await controller.read_projection(name)
        accepted_record = output_record_payloads_view(projection)["accepted-artifact"]
        if selected:
            assert input_bindings_view(projection)[verifier_id]["semantic_artifact"].record_ids == [
                "accepted-artifact"
            ]
        after_class = classify_write_worker_semantics(
            "unrelated-worker", unrelated, projection, edges=[]
        )
        patch = await controller.handle_command(
            name,
            result.projection_position,
            "submit_patch",
            {
                "patch_id": "unrelated-patch",
                "base_graph_position": result.projection_position,
                "ops": [{"op": "create_node", "node": unrelated}],
            },
            context=PatchCommandContext(
                run_id=name,
                current_graph_position=result.projection_position,
                proposed_by_node_id="operator",
                actor_role="human",
            ),
        )
        gate_result = await controller.handle_command(
            name,
            patch.projection_position,
            "evaluate_final_gate",
            {
                "node_id": "probe-gate",
            },
        )
        gate_records = [
            item.payload
            for item in gate_result.events
            if item.event_type == "output_record_accepted"
        ]
        assert gate_records, gate_result.events
        blocker_kinds = [item["kind"] for item in gate_records[0]["value"]["blockers"]]
        return {
            "case": name,
            "semantic_role": role,
            "schema_id": schema_id,
            "carrier": carrier,
            "batch_key": key,
            "callback_accepted": True,
            "controller_validated_reference": accepted_record.value.artifact_validation is not None,
            "declared_batch_ids": sorted(accepted_declared_batch_ids(projection)),
            "classification_before": before_class,
            "classification_after": after_class,
            "unrelated_patch_events": [
                {
                    "type": item.event_type,
                    "reason": item.payload.get("reason") or item.payload.get("rejection_reason"),
                }
                for item in patch.events
            ],
            "final_gate_blocker_kinds": blocker_kinds,
        }
    finally:
        await engine.dispose()


def assert_policy(row: dict, expected: set[str], *, referenced: bool) -> None:
    assert row["callback_accepted"] is True
    assert row["controller_validated_reference"] is referenced
    assert set(row["declared_batch_ids"]) == expected
    assert row["classification_before"] == "general_write"
    assert row["classification_after"] == (
        "invalid_declared_batch_write" if expected else "general_write"
    )
    assert row["unrelated_patch_events"][0]["type"] == (
        "graph_patch_rejected" if expected else "graph_patch_accepted"
    )
    assert ("final_gate_batch_contract_mismatch" in row["final_gate_blocker_kinds"]) is bool(
        expected
    )


@pytest.mark.graph_qualification
async def test_callback_selected_reference_and_inline_plan_control_same_admission_and_final_gate(
    tmp_path: Path,
) -> None:
    inline = await scenario(tmp_path, "inline", "implementation_plan", "inline")
    referenced = await scenario(tmp_path, "referenced", "implementation_plan", "reference")
    assert_policy(inline, {"batch-1"}, referenced=False)
    assert_policy(referenced, {"batch-1"}, referenced=True)
    assert inline["final_gate_blocker_kinds"] == referenced["final_gate_blocker_kinds"]


@pytest.mark.graph_qualification
async def test_accepted_benchmark_artifact_changes_no_worker_or_final_gate_authority(
    tmp_path: Path,
) -> None:
    row = await scenario(tmp_path, "benchmark", "benchmark_observations", "inline")
    assert_policy(row, set(), referenced=False)


@pytest.mark.graph_qualification
async def test_accepted_unbound_same_role_artifact_changes_no_worker_or_final_gate_authority(
    tmp_path: Path,
) -> None:
    row = await scenario(tmp_path, "unbound", "implementation_plan", "inline", selected=False)
    assert_policy(row, set(), referenced=False)
