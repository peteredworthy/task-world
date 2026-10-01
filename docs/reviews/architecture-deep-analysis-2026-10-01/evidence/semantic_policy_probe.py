"""Read-only architecture probe using disposable SQLite and artifact storage.

The compiled worker is extended with an optional typed semantic output before
seeding, exactly as in test_reliable_plan_execution_contract.py. There is no
model/runner/HTTP claim. Records go through GraphController callback acceptance;
the downstream patch goes through GraphController patch admission.
"""

import asyncio
import json
import tempfile
from pathlib import Path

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
)
from orchestrator.graph_runtime import GraphController


async def scenario(root: Path, name: str, role: str, carrier: str, key: str = "batch_id") -> dict:
    schema_id = "implementation-plan" if role == "implementation_plan" else "benchmark-observations"
    routine = RoutineConfig(
        id="semantic-probe", name="Semantic probe",
        semantic_artifact_schemas=[SemanticArtifactSchemaConfig(
            schema_id=schema_id, version=1, semantic_role=role,
            json_schema={"type": "object", "properties": {"batches": {"type": "array"}}},
        )],
        steps=[StepConfig(id="S1", title="Work", tasks=[TaskConfig(id="T1", title="Do")])],
    )
    engine = create_engine(root / f"{name}.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    artifacts = FilesystemArtifactStore(root / f"{name}-artifacts")
    clock, ids = FakeClock(), SequentialIdGenerator()
    controller = GraphController(sessions, clock, ids, auto_dispatch=False, artifact_store=artifacts)
    try:
        compiled = compile_routine(routine, clock, ids, run_id=name)
        compiled = [item.model_copy(update={"payload": {
            **item.payload, "outputs": [*item.payload["outputs"], {
                "port": "semantic_artifact", "direction": "output", "schema": "SemanticArtifact",
                "record_layers": ["graph_record"],
            }],
        }}) if item.event_type == "node_created" and item.payload.get("kind") == "worker"
            else item for item in compiled]
        result = await controller.handle_command(name, 0, "seed_compiled_events", {"events": compiled})
        for command in ("accept_run", "start"):
            result = await controller.handle_command(name, result.projection_position, command)
        result = await controller.handle_command(name, result.projection_position, "schedule_tick", {"max_grants": 1, "lease_seconds": 60})
        lease = next(item.payload for item in result.events if item.event_type == "lease_granted")
        node_id = str(lease["node_id"])
        result = await controller.handle_command(name, result.projection_position, "acknowledge_start", {
            "node_id": node_id, "lease_id": lease["lease_id"],
            "lease_generation": lease["generation"], "execution_id": lease["execution_id"],
        })
        before = await controller.read_projection(name)
        unrelated = {
            "node_id": "unrelated-worker", "kind": "worker", "role": "implementer",
            "state": "planned", "objective": "An independent ordinary task",
            "access_mode": "write", "effect_contract": "effectful_write",
            "acceptance": ["Independent task is done"],
        }
        before_class = classify_write_worker_semantics("unrelated-worker", unrelated, before, edges=[])
        result = await controller.handle_command(name, result.projection_position, "submit_patch", {
            "patch_id": "gate-patch", "base_graph_position": result.projection_position,
            "ops": [{"op": "create_node", "node": {
                "node_id": "probe-gate", "kind": "final_gate", "role": "final_gate",
                "state": "planned", "declared_batch_ids": [],
            }}],
        }, context=PatchCommandContext(run_id=name, current_graph_position=result.projection_position,
                                       proposed_by_node_id="operator", actor_role="human"))
        assert any(item.event_type == "graph_patch_accepted" for item in result.events), result.events
        value = {"semantic_role": role, "schema_id": schema_id, "schema_version": 1,
                 "authority_status": "accepted", "provenance": {"source": "worker"}}
        content = {"batches": [{key: "batch-1"}]} if carrier != "no-batches" else {"observations": []}
        if carrier == "reference":
            ref = await artifacts.put(json.dumps(content).encode(), media_type="application/json", encoding="utf-8")
            value["artifact_ref"] = ref.model_dump(mode="json")
        else:
            value["content"] = content
        record = {
            "record_id": "accepted-artifact", "record_kind": "graph_record", "record_type": "semantic_artifact",
            "schema_version": 1, "producer_node_id": node_id, "producer_port": "semantic_artifact",
            "port": "semantic_artifact", "schema": "SemanticArtifact", "value": value,
        }
        result = await controller.handle_command(name, result.projection_position, "submit_callback", {
            "node_id": node_id, "execution_id": lease["execution_id"], "lease_id": lease["lease_id"],
            "lease_generation": lease["generation"], "base_snapshot_id": lease["base_snapshot_id"],
            "observed_graph_position": result.projection_position, "idempotency_key": "callback-artifact",
            "payload_hash": "probe-hash", "payload": {"output_records": [record]}, "complete_node": False,
        })
        callback_events = [{"type": item.event_type, "reason": item.payload.get("reason")} for item in result.events]
        assert any(item.event_type == "callback_accepted" for item in result.events), callback_events
        # Reconstruct a new controller/session: do not depend on in-memory state.
        controller = GraphController(sessions, clock, ids, auto_dispatch=False, artifact_store=artifacts)
        projection = await controller.read_projection(name)
        accepted_record = output_record_payloads_view(projection)["accepted-artifact"]
        after_class = classify_write_worker_semantics("unrelated-worker", unrelated, projection, edges=[])
        patch = await controller.handle_command(name, result.projection_position, "submit_patch", {
            "patch_id": "unrelated-patch", "base_graph_position": result.projection_position,
            "ops": [{"op": "create_node", "node": unrelated}],
        }, context=PatchCommandContext(run_id=name, current_graph_position=result.projection_position,
                                       proposed_by_node_id="operator", actor_role="human"))
        gate_result = await controller.handle_command(name, patch.projection_position, "evaluate_final_gate", {
            "node_id": "probe-gate",
        })
        gate_records = [item.payload for item in gate_result.events if item.event_type == "output_record_accepted"]
        assert gate_records, gate_result.events
        blocker_kinds = [item["kind"] for item in gate_records[0]["value"]["blockers"]]
        return {
            "case": name, "semantic_role": role, "schema_id": schema_id, "carrier": carrier,
            "batch_key": key, "callback_accepted": True,
            "controller_validated_reference": accepted_record.value.artifact_validation is not None,
            "declared_batch_ids": sorted(accepted_declared_batch_ids(projection)),
            "classification_before": before_class, "classification_after": after_class,
            "unrelated_patch_events": [{"type": item.event_type, "reason": item.payload.get("reason") or item.payload.get("rejection_reason")} for item in patch.events],
            "final_gate_blocker_kinds": blocker_kinds,
        }
    finally:
        await engine.dispose()


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="architecture-semantic-") as temp:
        root = Path(temp)
        rows = [await scenario(root, *args) for args in [
            ("plan-inline", "implementation_plan", "inline"),
            ("plan-reference", "implementation_plan", "reference"),
            ("unrelated-artifact", "benchmark_observations", "inline"),
            ("unrelated-control", "benchmark_observations", "no-batches"),
            ("id-alias", "implementation_plan", "inline", "id"),
        ]]
    print(json.dumps({"boundary": "real GraphController callback and patch commands; fresh SQLite projection read; real artifact store",
                      "limits": "Optional output added to compiled fixture before seeding. No HTTP, managed runner, paid model, or end-to-end completion claim.",
                      "cases": rows}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
