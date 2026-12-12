"""Compile and bind version-one data operations using canonical graph records."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from orchestrator.config import ProgramCommand, RoutineProgram, CodingProgram, program_digest
from orchestrator.graph.models import (
    RoutineSnapshotRecord,
    SemanticArtifactRecord,
    StoredArtifactRef,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    edge_by_id,
    input_bindings_for_node_view,
    leases_view,
    node_payload_view,
    node_states_view,
    output_record_payload_view,
    output_record_payloads_by_type_view,
    semantic_schema_declarations_view,
)
from orchestrator.graph.semantic_artifacts import validate_semantic_artifact_content
from orchestrator.graph.delivery import (
    accepted_work,
    current_audit,
    delivery_blocker,
    inspection_operations,
    integration_candidate,
    integration_observation,
    delivery_definition,
    delivery_evidence,
    delivery_operation,
    failed_audit,
    delivery_check_receipts,
    validate_delivery_answer,
)


class ProgramCommandReceipt(BaseModel):
    """A settled observation or an explicit, non-executing conditional branch."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    source: Literal["data_command", "condition_passthrough"]
    binding: str
    command_sha256: str
    execution_id: str
    input_sha256: str
    output_sha256: str
    snapshot_id: str
    commit_sha: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    tree_sha: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    duration_ms: int = Field(ge=0)
    exit_code: int | None
    stdout_ref: StoredArtifactRef | None
    stderr_ref: StoredArtifactRef | None


def program_passthrough(
    operation: dict[str, Any], inputs: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """Resolve a declared condition from the same immutable value used on stdin."""
    when = operation.get("when")
    if not when:
        return None
    original = inputs[when["port"]]
    items = original.get(when["nonempty"])
    if not isinstance(items, (list, tuple)):
        raise ValueError("conditional input is missing its required array")
    return None if items else original


def program_submission_error(
    projection: GraphProjection,
    node_id: str,
    execution_id: str,
    snapshot_id: str,
    record: SemanticArtifactRecord,
    *,
    verified: set[str] | None = None,
) -> str | None:
    """Prove producer, current receiver and every original input at publication."""
    try:
        operation = _operation(projection, node_id)
        packet = _bound_packet(projection, node_id, verified if verified is not None else set())
        value = record.value
        if (
            record.producer_node_id != node_id
            or record.record_id != f"semantic-artifact-{execution_id}-semantic_artifact"
            # Bounded projections retain the nested semantic version while
            # omitting the outer event envelope's version on readback.
            or (
                record.schema_version != 1
                and (verified is None or record.schema_version is not None)
            )
            or value.schema_id != operation["contract"]
            or value.schema_version != 1
            or value.semantic_role != packet["receiver"]["meaning"]
            or value.validation_status != "validated"
            or value.authority_status != "accepted"
            or value.content is None
            or list(value.source_record_ids) != [s["record_id"] for s in packet["sources"].values()]
            or value.provenance.get("execution_id") != execution_id
        ):
            return "program submission does not match its frozen receiver or source records"
        if operation["handler"] == "agent":
            if operation.get("purpose"):
                try:
                    validate_delivery_answer(projection, node_id, value.content)
                except ValidationError as error:
                    issue = error.errors(include_input=False, include_url=False)[0]
                    return f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}"[:512]
                except ValueError as error:
                    return str(error)[:512]
            return (
                None
                if value.provenance.get("source") == "agent_submit"
                else "expected agent submission"
            )
        receipt = ProgramCommandReceipt.model_validate(value.provenance)
        if operation.get("accepted_candidate"):
            state = integration_candidate(projection, node_id)
            if (
                state.snapshot_id != snapshot_id
                or not state.git
                or state.git.commit_sha != receipt.commit_sha
                or state.git.tree_sha != receipt.tree_sha
            ):
                return "integration result targets another candidate"
        if (
            receipt.binding != operation["binding"]
            or receipt.command_sha256 != program_digest(operation["command"])
            or receipt.snapshot_id != snapshot_id
            or receipt.input_sha256 != program_digest(packet["inputs"])
            or receipt.output_sha256 != program_digest(value.content)
        ):
            return "data command invocation receipt does not match the frozen binding"
        original = program_passthrough(operation, packet["inputs"])
        if original is None:
            if (
                receipt.source != "data_command"
                or receipt.exit_code != 0
                or receipt.stdout_ref is None
            ):
                return "data command requires a successful invocation receipt"
        elif (
            receipt.source != "condition_passthrough"
            or receipt.exit_code is not None
            or receipt.stdout_ref is not None
            or receipt.stderr_ref is not None
            or value.content != original
        ):
            return "conditional command must forward its exact input without invocation"
    except (KeyError, ValueError):
        return "program submission has invalid receiver or command evidence"
    return None


def program_parameters(
    program: RoutineProgram | CodingProgram, supplied: dict[str, Any]
) -> dict[str, Any]:
    unknown = supplied.keys() - program.parameters.keys() - {"graph_execution_budget"}
    if unknown:
        raise ValueError(f"undeclared parameters {sorted(unknown)}")
    parameters: dict[str, Any] = {}
    for key, rule in program.parameters.items():
        value = supplied.get(key, rule.default)
        try:
            rule.validate_value(value)
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from exc
        parameters[key] = value
    return parameters


def compile_program(program: RoutineProgram, config: dict[str, Any]) -> dict[str, Any]:
    parameters = {key: config.get(key, rule.default) for key, rule in program.parameters.items()}
    commands = config.get("_program_commands", {})
    nodes: dict[str, dict[str, Any]] = {}
    for key, receiver in program.receivers().items():
        spec = program.nodes[key]
        contract = program.contracts[receiver]
        operation: dict[str, Any] = {
            "node": key,
            "handler": spec.kind,
            "reply": "semantic_artifact",
            "ports": {
                name: port.model_dump(mode="json", by_alias=True)
                for name, port in spec.inputs.items()
            },
            "output": spec.output,
            "contract": receiver,
            "digest": contract.digest(),
            "objective": spec.objective,
            "parameters": parameters,
        }
        if spec.binding:
            if spec.binding not in commands:
                raise ValueError(f"missing approved command {spec.binding}")
            command = ProgramCommand.model_validate(commands[spec.binding])
            operation["command"] = command.model_dump(mode="json")
            operation["binding"] = spec.binding
            if spec.when:
                operation["when"] = spec.when.model_dump(mode="json")
        else:
            operation["agent"] = spec.agent
        nodes[key] = operation
    return {
        "version": program.version,
        "nodes": nodes,
        "result": program.result.model_dump(mode="json", by_alias=True),
    }


def program_node(key: str, op: dict[str, Any]) -> dict[str, Any]:
    command = op["handler"] == "command"
    payload: dict[str, Any] = {
        "node_id": f"program-{key}",
        "state": "planned",
        "kind": "check" if command else "worker",
        "role": "data_command" if command else "data_agent",
        "title": key,
        "program_operation": op,
        "max_attempts": 2,
        "attempt_number": 1,
        "semantic_schema_id": op["contract"],
        "semantic_schema_version": 1,
        "authority": {
            "allowed_actions": ["submit_records"],
            "resource_claims": [{"mode": "read", "scope": "repo", "paths": ["."]}],
        },
        "inputs": [
            {
                "port": "routine_snapshot",
                "direction": "input",
                "schema": "RoutineSnapshot",
                "required": True,
            },
            *(
                {
                    "port": f"input_{name}",
                    "direction": "input",
                    "schema": "SemanticArtifact",
                    "required": True,
                }
                for name in op["ports"]
            ),
        ],
        "outputs": [
            {
                "port": "semantic_artifact",
                "direction": "output",
                "record_layers": ["graph_record"],
                "schema": "SemanticArtifact",
                "required": True,
            }
        ],
    }
    if command:
        payload.update(
            command_binding=op["binding"],
            command_definition={
                "id": op["binding"],
                "argv": op["command"]["argv"],
                "timeout_seconds": op["command"]["timeout_seconds"],
            },
        )
    else:
        payload.update(
            access_mode="read_only",
            effect_contract="read_only_semantic",
            builder_agent=op["agent"],
            task_context=op["objective"],
        )
        payload["outputs"].append(
            {
                "port": "file_state",
                "direction": "output",
                "schema": "FileStateRecord",
                "required": False,
            }
        )
    return payload


def _operation(projection: GraphProjection, node_id: str) -> dict[str, Any]:
    node = node_payload_view(projection, node_id) or {}
    operation = node.get("program_operation")
    snapshot = output_record_payload_view(projection, "routine-snapshot-record")
    binding = input_bindings_for_node_view(projection, node_id).get("routine_snapshot")
    if not isinstance(snapshot, RoutineSnapshotRecord) or not snapshot.value.program:
        raise ValueError(f"{node_id}: missing frozen program")
    definition = snapshot.value.program
    expected = delivery_operation(definition, node_id.removeprefix("program-"))
    if not expected and definition.get("inspection_template"):
        expected = next(
            (
                op
                for work in accepted_work(projection, definition)
                for op in inspection_operations(definition, work)
                if "program-" + op["node"] == node_id
            ),
            None,
        )
    if (
        not operation
        or not binding
        or binding.record_ids != [snapshot.record_id]
        or node_id != f"program-{operation['node']}"
        or expected != operation
        or node.get("semantic_schema_id") != operation["contract"]
    ):
        raise ValueError(f"{node_id}: missing or inconsistent frozen program binding")
    return operation


def _fact(
    projection: GraphProjection, record_id: str, source: str, contract: str, verified: set[str]
) -> SemanticArtifactRecord:
    record = output_record_payload_view(projection, record_id)
    producer = f"program-{source.split('.')[0]}"
    if (
        not isinstance(record, SemanticArtifactRecord)
        or record.producer_node_id != producer
        or record.value.schema_id != contract
        or record.value.schema_version != 1
        or record.value.authority_status != "accepted"
        or record.value.validation_status != "validated"
        or record.value.content is None
    ):
        raise ValueError(f"{source}: invalid receiver evidence {record_id}")
    error = validate_semantic_artifact_content(
        record, semantic_schema_declarations_view(projection)
    )
    if error:
        raise ValueError(error)
    if record_id not in verified:
        # Re-bind each original invocation once, even on a fan-out followed
        # by a join. A validated value alone cannot attest a command exit.
        execution = record.value.provenance.get("execution_id")
        leases = [
            lease
            for lease in leases_view(projection).values()
            if lease.node_id == producer and lease.execution_id == execution
        ]
        if (
            len(leases) != 1
            or not isinstance(execution, str)
            or not leases[0].base_snapshot_id
            or node_states_view(projection).get(producer) != "completed"
        ):
            raise ValueError(f"{source}: missing accepted execution for {record_id}")
        error = program_submission_error(
            projection, producer, execution, leases[0].base_snapshot_id, record, verified=verified
        )
        if error:
            raise ValueError(f"{source}: {error}")
        verified.add(record_id)
    return record


def program_packet(projection: GraphProjection, node_id: str) -> dict[str, Any]:
    return _bound_packet(projection, node_id, set())


def _bound_packet(projection: GraphProjection, node_id: str, verified: set[str]) -> dict[str, Any]:
    operation = _operation(projection, node_id)
    bindings = input_bindings_for_node_view(projection, node_id)
    sources: dict[str, Any] = {}
    values: dict[str, Any] = {}
    for name, port in sorted(operation["ports"].items()):
        binding = bindings.get(f"input_{name}")
        edge = edge_by_id(projection, binding.edge_id) if binding and binding.edge_id else None
        if (
            not binding
            or len(binding.record_ids) != 1
            or not edge
            or edge.to_node_id != node_id
            or edge.to_port != f"input_{name}"
            or edge.from_node_id != "program-" + port["from"].split(".")[0]
            or edge.from_port != "semantic_artifact"
        ):
            raise ValueError(f"{node_id}.{name}: missing exact input edge")
        record = _fact(projection, binding.record_ids[0], port["from"], port["contract"], verified)
        sources[name] = {
            "edge_id": edge.edge_id,
            "record_id": record.record_id,
            "producer": record.producer_node_id,
            "source": port["from"],
            "bound_at": binding.bound_at_position,
        }
        values[name] = record.value.content
    declaration = semantic_schema_declarations_view(projection).get((operation["contract"], 1))
    if not declaration:
        raise ValueError(f"{node_id}: missing receiver contract")
    definition = declaration.value.model_dump(mode="json")
    receiver = {"schema": definition["json_schema"], "meaning": definition["semantic_role"]}
    if program_digest(receiver) != operation["digest"]:
        raise ValueError(f"{node_id}: receiver digest mismatch")
    definition = delivery_definition(projection) if operation.get("purpose") else None
    extra = (
        delivery_evidence(
            projection,
            definition,
            review_count=operation.get("review_count"),
            planning=operation["purpose"] == "proposal",
        )
        if definition
        else {}
    )
    if operation.get("include_specification"):
        frozen = delivery_definition(projection)
        if not frozen:
            raise ValueError("inventory requires the frozen specification")
        extra["specification"] = frozen["specification"]
    sources.update(extra.pop("sources", {}))
    return {
        "node": operation["node"],
        "objective": operation["objective"],
        "parameters": operation["parameters"],
        "inputs": values,
        "sources": sources,
        "receiver": receiver,
        "contract_digest": operation["digest"],
        **extra,
    }


def program_verifier_inspections(
    projection: GraphProjection, node_id: str
) -> tuple[dict[str, Any], ...]:
    if not delivery_definition(projection):
        return ()
    from orchestrator.graph.verification_decision import candidate_inspections_for_verifier

    binding = input_bindings_for_node_view(projection, node_id).get("candidate_under_test")
    if not binding or len(binding.record_ids) != 1:
        raise ValueError(f"{node_id}: expected one bound candidate")
    return candidate_inspections_for_verifier(projection, binding.record_ids[0])


def program_assignment(projection: GraphProjection, agent_id: str) -> dict[str, Any] | None:
    snapshot = output_record_payload_view(projection, "routine-snapshot-record")
    if not isinstance(snapshot, RoutineSnapshotRecord) or not snapshot.value.program:
        return None
    assignments = snapshot.value.program.get("assignments", {})
    return assignments.get(agent_id)


def program_task_packet(projection: GraphProjection, node_id: str) -> dict[str, Any] | None:
    """Supply both recipients the exact same assigned scope, readings and specification."""
    definition = delivery_definition(projection)
    if not definition:
        return None
    node = node_payload_view(projection, node_id) or {}
    if not node.get("task_region_id"):
        return None
    work = accepted_work(projection, definition)
    unit = next((w for w in work if w.key == node.get("task_id")), None)
    if not unit:
        raise ValueError(f"{node_id}: no work declaration")
    worker = f"worker-delivery-{unit.key}"
    inputs = input_bindings_for_node_view(projection, worker)
    observations: list[dict[str, Any]] = []
    for i, op in enumerate(inspection_operations(definition, unit)):
        binding = inputs.get(f"inspection_{i}")
        edge = edge_by_id(projection, binding.edge_id) if binding and binding.edge_id else None
        if (
            not binding
            or len(binding.record_ids) != 1
            or not edge
            or edge.to_node_id != worker
            or edge.to_port != f"inspection_{i}"
            or edge.from_node_id != "program-" + op["node"]
            or edge.from_port != "semantic_artifact"
        ):
            raise ValueError(f"{worker}: missing required inspection {i}")
        fact = _fact(projection, binding.record_ids[0], op["node"] + ".data", "inspection", set())
        observations.append(
            {"record_id": fact.record_id, "question": op["objective"], "value": fact.value.content}
        )
    current_checks = {}
    if node.get("kind") == "verifier":
        current_checks = {
            "minimum_grades": node["submission_template"]["minimum_grades"],
            "current_checks": delivery_check_receipts(
                projection, definition, unit, node_id, require_pass=False
            ),
        }
    correction: dict[str, Any] = {}
    index = work.index(unit)
    if finding := failed_audit(projection, definition, work[:index]):
        correction["failed_audit"] = finding
    if definition["definition"].get("integration_command"):
        failed = integration_observation(projection, index)
        if failed and failed.value.content and not failed.value.content["passed"]:
            correction = {"failed_record": failed.record_id, "integration": failed.value.content}
    preset = CodingProgram.model_validate(definition["definition"])
    feature_context = {
        key: text
        for key, text in preset.requirement_text.items()
        if key in unit.covers and key in preset.feature_requirements
    }
    return {
        **correction,
        **current_checks,
        "work": unit.model_dump(mode="json"),
        "specification": definition["specification"],
        "feature_context": feature_context,
        "inspections": observations,
        "checks": {
            k: definition["commands"][k]["argv"]
            for k in unit.checks or definition["definition"]["checks"]
        },
    }


def program_inputs(projection: GraphProjection, node_id: str) -> dict[str, dict[str, Any]]:
    return program_packet(projection, node_id)["inputs"]


def program_blocker(projection: GraphProjection) -> str | None:
    return delivery_blocker(projection)


def program_result(projection: GraphProjection) -> dict[str, Any]:
    from orchestrator.graph.projections import iter_final_invariant_blockers

    snapshot = output_record_payload_view(projection, "routine-snapshot-record")
    if not isinstance(snapshot, RoutineSnapshotRecord) or not snapshot.value.program:
        raise ValueError("No typed result declared")
    result = snapshot.value.program["result"]
    if definition := delivery_definition(projection):
        result = {**result, "from": current_audit(projection, definition) + ".data"}
        if reason := program_blocker(projection):
            raise ValueError(reason)
    node_id = "program-" + result["from"].split(".")[0]
    facts = [
        v
        for v in output_record_payloads_by_type_view(projection, (SemanticArtifactRecord,)).values()
        if v.producer_node_id == node_id
    ]
    if len(facts) != 1 or node_states_view(projection).get(node_id) != "completed":
        raise ValueError(f"Awaiting {result['from']}")
    verified: set[str] = set()
    record = _fact(projection, facts[0].record_id, result["from"], result["contract"], verified)
    packet = _bound_packet(projection, node_id, verified)
    if record.value.source_record_ids != [s["record_id"] for s in packet["sources"].values()]:
        raise ValueError(f"{node_id}: result provenance mismatch")
    return {
        **result,
        "record_id": record.record_id,
        "content": record.value.content,
        "sources": packet["sources"],
        "contract_digest": packet["contract_digest"],
        "definition_sha256": snapshot.value.content_hash,
        "outstanding_count": sum(1 for _ in iter_final_invariant_blockers([], projection)),
    }
