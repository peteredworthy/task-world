"""Pure routine-to-graph compiler.

The compiler maps routine YAML models to initial graph facts without loading
files, touching a database, or consulting runtime state. Steps are represented
as grouping metadata on task regions rather than nodes; this keeps the
single-task graph minimal while preserving step order through dependency edges
between adjacent step regions.

Auto-verify compiles to one check node per item so each command has independent
state, retry, and future appeal semantics. Fan-out input glob expansion is
runtime work because the pure compiler does not inspect files; fan-out therefore
compiles to one reader template plus a distinct synthesis/join template node
that runtime expansion can multiply before the worker consumes joined inputs.

Graph node metadata persists stable Agent IDs. Dispatch loads the current Agent
configuration by ID, preserving bindings across display-name changes.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from typing import Any, cast

from orchestrator.config import RequiredBatchCommandPolicy
from orchestrator.graph.program import compile_program, program_node
from orchestrator.config import CodingProgram, CodingProposal, CodingWork, program_digest
from orchestrator.graph.delivery import (
    after_review,
    audit_key,
    compile_delivery,
    delivery_contracts,
    delivery_task,
    accepted_work,
    delivery_definition,
    delivery_operation,
    inspection_operations,
)
from orchestrator.graph.projection_models import GraphProjection
from orchestrator.graph.projection_queries import (
    node_payload_view,
    task_units_view,
    output_record_payloads_view,
)
from orchestrator.graph.models import SemanticArtifactRecord, VerificationReportRecord
from orchestrator.config.models import (
    resolve_agent_id,
    AutoVerifyItemConfig,
    RoutineConfig,
    SemanticArtifactSchemaConfig,
    StepConfig,
    TaskConfig,
)
from orchestrator.config.enums import StepType
from orchestrator.config.template_vars import resolve_plain_variables
from orchestrator.graph.command_types import Clock, IdGenerator
from orchestrator.graph.boundary_types import MAX_EVENT_ENVELOPE_BYTES
from orchestrator.graph.verification_assessment import minimum_grade
from orchestrator.graph.clock import FakeClock, SequentialIdGenerator
from orchestrator.graph.task_identity import step_graph_node_id, task_region_id
from orchestrator.graph.contracts import (
    DEFAULT_NODE_CONTRACTS,
    validate_edge_payload,
    validate_node_payload,
)
from orchestrator.graph.decisions import (
    decision_plan_declaration,
    verification_judgment_declaration,
)
from orchestrator.graph.reliable_plan_evaluation import ReliablePlanRuntimeLimits
from orchestrator.graph.cache_authority import (
    CacheAuthorityDeclaration,
    CacheAuthorityPolicy,
    CacheScanBudget,
    POLICY_VERSION,
    BUILTIN_SECRET_ENTROPY_THRESHOLD,
    BUILTIN_SECRET_NAME_PATTERNS,
    BUILTIN_TOOL_CACHE_PATTERNS,
    cache_authority_hash,
    canonicalize_cache_authority,
)
from orchestrator.graph.models import (
    Actor,
    ActorKind,
    ArtifactReferenceRecord,
    EventEnvelope,
    NodeCreatedPayload,
    RequirementRecord,
    RoutineSnapshotRecord,
    RunContextRecord,
    SemanticSchemaDeclarationRecord,
    TaskUnitDeclaredPayload,
)
from orchestrator.graph.retry_policy import DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS
from orchestrator.graph.reliable_plan_evaluation import (
    ReliablePlanAssignmentCarrier,
    ReliablePlanAssignmentRole,
    reliable_plan_assignment_carrier,
)


def compile_routine(
    routine: RoutineConfig,
    clock: Clock,
    id_gen: IdGenerator,
    *,
    run_id: str,
    source_path: str | None = None,
    source_ref: str | None = None,
    run_config: dict[str, Any] | None = None,
    task_units: bool = False,
) -> list[EventEnvelope]:
    """Compile a validated routine config into ordered initial graph events.

    The returned events are append-ready graph facts with placeholder
    positions. The effectful store assigns durable run-local positions when the
    events are seeded.

    `task_units` declares each compiled task as a task unit that revises in
    place (docs/plans/2026-11-29-task-revision-loop.md). Run creation enables
    it by default for fixed routines and seeding passes the saved choice.
    """
    _validate_routine_supported_semantics(routine)
    builder = _Compiler(
        routine,
        clock,
        id_gen,
        run_id,
        source_path,
        source_ref,
        run_config,
        task_units=task_units,
    )
    events = builder.compile()
    _validate_compiled_graph_structure(events)
    return events


def validate_graph_routine(
    routine: RoutineConfig, *, task_units: bool = False, run_config: dict[str, Any] | None = None
) -> None:
    """Validate the same generated topology that seeding will accept."""
    _validate_decision_v1_steps(routine)
    events = compile_routine(
        routine,
        FakeClock(),
        SequentialIdGenerator(),
        run_id="routine-validation",
        run_config=run_config,
        task_units=task_units,
    )
    if routine.graph:
        # Leave room for the permanent run, position and event identities,
        # plus the source path and revision inserted by the seed writer.
        for event in events:
            if len(event.model_dump_json().encode()) > MAX_EVENT_ENVELOPE_BYTES - 1024:
                raise ValueError(f"program {event.event_type} exceeds the durable event size limit")


def _validate_decision_v1_steps(routine: RoutineConfig) -> None:
    """Refuse decision-v1 on routines with fixed tasks.

    Under decision-v1, dispatch answers a node by its role and semantic stage,
    which only planner-built nodes carry. A compiled task's worker and verifier
    have neither, so each would fail at dispatch with "unrecognized role/stage".
    """
    if routine.agent_interaction_contract != "decision-v1":
        return
    fixed = [step.id for step in routine.steps if step.tasks]
    if fixed:
        raise ValueError(
            "agent_interaction_contract decision-v1 needs planner steps only; "
            f"these steps have fixed tasks: {', '.join(fixed)}"
        )


def _validate_routine_supported_semantics(routine: RoutineConfig) -> None:
    """Reject routine semantics that graph compilation cannot preserve."""
    for step in routine.steps:
        prefix = f"steps[{step.id}]"
        if step.file is not None:
            raise ValueError(f"{prefix}.file is unsupported by graph execution")
        if step.child_routines and step.kind != "planner":
            raise ValueError(f"{prefix}.child_routines is supported only on planner steps")
        if step.kind == "planner" and step.tasks:
            raise ValueError(f"{prefix}.tasks is unsupported on planner steps in graph execution")
        if step.condition is not None:
            if step.condition.when is not None:
                raise ValueError(f"{prefix}.condition.when is unsupported by graph execution")
            if step.condition.repeat_for is not None:
                raise ValueError(f"{prefix}.condition.repeat_for is unsupported by graph execution")
        if step.transitions is not None:
            raise ValueError(f"{prefix}.transitions is unsupported by graph execution")
        if step.type != StepType.STANDARD:
            raise ValueError(f"{prefix}.type is unsupported by graph execution")
        if step.dry_run is not None:
            raise ValueError(f"{prefix}.dry_run is unsupported by graph execution")
        if step.step_auto_verify:
            raise ValueError(f"{prefix}.step_auto_verify is unsupported by graph execution")
        if step.kind == "planner" and step.gate is not None:
            raise ValueError(f"{prefix}.gate is unsupported on planner steps in graph execution")
        for task in step.tasks:
            if task.model_overrides is not None:
                raise ValueError(
                    f"{prefix}.tasks[{task.id}].model_overrides is unsupported by graph execution"
                )
            if task.script is not None:
                raise ValueError(
                    f"{prefix}.tasks[{task.id}].script is unsupported by graph execution"
                )
        if step.kind != "planner" and not step.tasks and step.gate is None:
            raise ValueError(f"{prefix} has no tasks or gate")


class _Compiler:
    def __init__(
        self,
        routine: RoutineConfig,
        clock: Clock,
        id_gen: IdGenerator,
        run_id: str,
        source_path: str | None,
        source_ref: str | None,
        run_config: dict[str, Any] | None,
        *,
        task_units: bool = False,
        frozen_program: dict[str, Any] | None = None,
    ) -> None:
        self._task_units = task_units
        self._routine_template = routine
        self._run_config = dict(run_config or {})
        self._routine = resolve_routine_inputs(routine, self._run_config)
        self._program = frozen_program or (
            compile_delivery(routine.graph, self._run_config)
            if isinstance(routine.graph, CodingProgram)
            else compile_program(routine.graph, self._run_config)
            if routine.graph
            else None
        )
        self._clock = clock
        self._id_gen = id_gen
        self._run_id = run_id
        self._source_path = source_path
        self._source_ref = source_ref
        self._reliable_plan_carrier = self._validated_reliable_plan_carrier()
        self._events: list[EventEnvelope] = []
        self._inspection_inputs: dict[str, list[dict[str, Any]]] = {}
        self._stem_counts = _task_stem_counts(self._routine)
        self._task_owners = {
            _task_region_id(step, task): (step.id, task.id, task.title)
            for step in self._routine.steps
            for task in step.tasks
        }
        self._has_planner_step = any(step.kind == "planner" for step in self._routine.steps)
        self._dynamic_feature_inputs = _dynamic_feature_inputs(self._routine, self._run_config)
        self._cache_authority_policy = _cache_authority_policy(self._routine)
        self._cache_authority_hash = cache_authority_hash(self._cache_authority_policy)

    def _validated_reliable_plan_carrier(self) -> ReliablePlanAssignmentCarrier | None:
        skeleton_id = self._run_config.get("reliable_plan_skeleton_id")
        if skeleton_id is None:
            return None
        selected_runner = self._run_config.get("reliable_plan_selected_runner_type")
        if not isinstance(selected_runner, str):
            raise ValueError("reliable-plan compilation requires controller-selected runner type")
        return reliable_plan_assignment_carrier(
            skeleton_id=str(skeleton_id),
            arm=self._run_config.get("reliable_plan_model_assignments"),
            selected_runner_type=selected_runner,
        )

    def _stamp_assignment(
        self,
        payload: dict[str, Any],
        role: ReliablePlanAssignmentRole,
    ) -> None:
        carrier = self._reliable_plan_carrier
        if carrier is None:
            return
        assignment = carrier.assignment_for(role)
        payload.update(
            {
                "reliable_plan_assignment_carrier": carrier.model_dump(mode="json"),
                "reliable_plan_assignment_role": role,
                "reliable_plan_selected_runner_type": carrier.selected_runner_type,
                "reliable_plan_skeleton_id": carrier.skeleton_id,
                "runner_model_override": assignment.model,
                "profile": assignment.profile.value,
            }
        )

    def compile(self) -> list[EventEnvelope]:
        self._create_root()
        self._create_routine_snapshot()
        if isinstance(self._routine.graph, CodingProgram):
            preset = self._routine.graph
            for index, work in enumerate(preset.work):
                self._delivery_work(work, index)
            self._delivery_question(
                "audit" if preset.work else "plan-1", preset.work[-1] if preset.work else None
            )
            return self._events
        if self._program:
            for key, op in self._program["nodes"].items():
                node = program_node(key, op)
                self._node(node)
                self._bind_routine_snapshot(node["node_id"])
                for name, port in op["ports"].items():
                    self._edge(
                        "program-" + port["from"].split(".")[0],
                        "semantic_artifact",
                        node["node_id"],
                        f"input_{name}",
                        purpose="program_input",
                    )
            return self._events
        self._compile_dynamic_feature_acceptance_requirement()

        prior_step_terminals: list[str] = []
        for step_index, step in enumerate(self._routine.steps):
            step_entries: list[str] = []
            step_terminals: list[str] = []

            if step.kind == "planner":
                planner_id = self._create_planner_head(step, step_index)
                step_entries.append(planner_id)
                step_terminals.append(planner_id)
                for upstream_node_id in prior_step_terminals:
                    self._edge(
                        upstream_node_id,
                        "completion",
                        planner_id,
                        "prior_step_completion",
                        purpose="step_order",
                        dependency_type="state_dependency",
                    )
                prior_step_terminals = step_terminals
                continue

            gate_id = self._create_step_gate(step, step_index)
            if gate_id is not None:
                step_entries.append(gate_id)

            for task_index, task in enumerate(step.tasks):
                compiled = self._compile_task(step, task, step_index, task_index, gate_id)
                step_entries.extend(compiled.entry_node_ids)
                step_terminals.extend(compiled.terminal_node_ids)

            for upstream_node_id in prior_step_terminals:
                for entry_node_id in step_entries:
                    self._edge(
                        upstream_node_id,
                        "completion",
                        entry_node_id,
                        "prior_step_completion",
                        purpose="step_order",
                        dependency_type="state_dependency",
                    )
            prior_step_terminals = step_terminals or step_entries

        return self._events

    def _delivery_question(
        self, key: str, after: CodingWork | None, *, bound_report: str | None = None
    ) -> None:
        assert self._program
        operation = delivery_operation(self._program, key)
        if not operation:
            raise ValueError(f"unknown question {key}")
        node = program_node(key, operation)
        if after:
            node.update(
                base_snapshot_selection="accepted_region",
                base_snapshot_region_id=task_region_id("delivery", after.key),
            )
            node["inputs"].append(
                {
                    "port": "dependency_verification_1",
                    "direction": "input",
                    "schema": "VerificationReport",
                    "required": True,
                }
            )
        if key == "plan-1":
            inventory = program_node("inventory", self._program["nodes"]["inventory"])
            self._node(inventory)
            self._bind_routine_snapshot(inventory["node_id"])
        self._node(node)
        self._bind_routine_snapshot(node["node_id"])
        if key == "plan-1":
            self._edge(
                "program-inventory",
                "semantic_artifact",
                node["node_id"],
                "input_inventory",
                purpose="program_input",
            )
        if after:
            edge = self._edge(
                f"verifier-delivery-{after.key}",
                "verification_report",
                node["node_id"],
                "dependency_verification_1",
                purpose="accepted_work",
            )
            if bound_report:
                self._bind(edge, node["node_id"], "dependency_verification_1", [bound_report])

    def _delivery_work(
        self, work: CodingWork, index: int, *, bound_report: str | None = None
    ) -> None:
        assert self._program
        step, task = delivery_task(self._program, work)
        region = _task_region_id(step, task)
        self._task_owners[region] = (step.id, task.id, task.title)
        readers = inspection_operations(self._program, work)
        self._inspection_inputs[region] = readers
        for op in readers:
            node = program_node(op["node"], op)
            if work.needs:
                node.update(
                    base_snapshot_selection="accepted_region",
                    base_snapshot_region_id=task_region_id("delivery", work.needs[0]),
                )
                node["inputs"].append(
                    {
                        "port": "dependency_verification_1",
                        "direction": "input",
                        "schema": "VerificationReport",
                        "required": True,
                    }
                )
            self._node(node)
            self._bind_routine_snapshot(node["node_id"])
            if work.needs:
                edge = self._edge(
                    f"verifier-delivery-{work.needs[0]}",
                    "verification_report",
                    node["node_id"],
                    "dependency_verification_1",
                    purpose="accepted_work",
                )
                if bound_report:
                    self._bind(edge, node["node_id"], "dependency_verification_1", [bound_report])
        compiled = self._compile_task(step, task, 0, index, None)
        for i, op in enumerate(readers):
            self._edge(
                "program-" + op["node"],
                "semantic_artifact",
                compiled.entry_node_ids[0],
                f"inspection_{i}",
                purpose="inspection",
            )
        if work.needs:
            edge = self._edge(
                f"verifier-delivery-{work.needs[0]}",
                "verification_report",
                compiled.entry_node_ids[0],
                "dependency_verification_1",
                purpose="accepted_work",
            )
            if bound_report:
                self._bind(
                    edge, compiled.entry_node_ids[0], "dependency_verification_1", [bound_report]
                )

    def expand(
        self, work: CodingWork, index: int, finish: bool, report: str | None, audit: str
    ) -> list[EventEnvelope]:
        self._delivery_work(work, index, bound_report=report)
        key = audit if finish else f"plan-{index + 2}"
        if finish and self._program and self._program["definition"].get("integration_command"):
            key = f"integration-{index + 1}"
            if self._program["definition"].get("parallel_audit"):
                self._delivery_question(audit, work)
        self._delivery_question(key, work)
        return self._events

    def _create_root(self) -> None:
        run_context_record = RunContextRecord.model_validate(
            {
                "record_id": "run-context",
                "record_kind": "graph_record",
                "record_type": "run_context",
                "producer_node_id": "root",
                "port": "run_context",
                "schema": "RunContext",
                "value": {
                    "routine_id": self._routine.id,
                    "routine_name": self._routine.name,
                    "planner_generation_budget": self._routine.planner_generation_budget
                    if self._has_planner_step
                    else None,
                },
            }
        )
        payload: dict[str, Any] = {
            "node_id": "root",
            "kind": "root",
            "state": "completed",
            "role": "run_root",
            "outputs": [
                {
                    "port": "run_context",
                    "direction": "output",
                    "schema": "RunContext",
                    "record_layers": ["graph_record"],
                },
                {
                    "port": "routine_snapshot",
                    "direction": "output",
                    "schema": "RoutineSnapshot",
                    "record_layers": ["graph_record"],
                },
            ],
            "run_context_record": run_context_record.model_dump(mode="json"),
            "routine": {
                "id": self._routine.id,
                "name": self._routine.name,
            },
        }
        if self._has_planner_step:
            payload["planner_generation_budget"] = self._routine.planner_generation_budget
        self._stamp_assignment(payload, "planner")
        if self._reliable_plan_carrier is not None:
            payload.update(
                {
                    "reliable_plan_one_horizon_authorized": bool(
                        self._run_config.get("reliable_plan_one_horizon_authorized")
                    ),
                    "reliable_plan_remaining_horizons": self._run_config.get(
                        "reliable_plan_remaining_horizons", 0
                    ),
                    "reliable_plan_qualification_evidence_hash": self._run_config.get(
                        "reliable_plan_qualification_evidence_hash"
                    ),
                }
            )
        self._node(payload)
        self._accept_record(run_context_record.model_dump(mode="json"))

    def follow_up(self, key: str, work: CodingWork, report_id: str | None) -> list[EventEnvelope]:
        self._delivery_question(key, work, bound_report=report_id)
        return self._events

    def _create_routine_snapshot(self) -> None:
        cache_authority_preimage = canonicalize_cache_authority(self._cache_authority_policy)
        snapshot_value = {
            "routine_id": self._routine.id,
            "name": self._routine.name,
            "description": self._routine.description,
            "content_hash": _routine_content_hash(self._routine_template),
            "source_path": self._source_path,
            "source_ref": self._source_ref,
            "step_count": len(self._routine.steps),
            "task_count": sum(len(step.tasks) for step in self._routine.steps),
            "builder_agent": self._routine.builder_agent,
            "verifier_agent": self._routine.verifier_agent,
            "task_units": self._task_units,
            "dynamic_feature": self._dynamic_feature_inputs,
            "cache_authority_preimage": cache_authority_preimage,
            "cache_authority_hash": self._cache_authority_hash,
            "cache_authority_version": POLICY_VERSION,
        }
        if self._program:
            self._program["assignments"] = self._run_config.get("_program_assignments", {})
            snapshot_value["program"] = self._program
        if self._routine.agent_interaction_contract is not None:
            snapshot_value["agent_interaction_contract"] = self._routine.agent_interaction_contract
        snapshot_record = RoutineSnapshotRecord.model_validate(
            {
                "record_id": _ROUTINE_SNAPSHOT_RECORD_ID,
                "record_kind": "graph_record",
                "record_type": "routine_snapshot",
                "producer_node_id": _ROUTINE_SNAPSHOT_NODE_ID,
                "port": "snapshot",
                "schema": "RoutineSnapshot",
                "value": snapshot_value,
            }
        )
        self._node(
            {
                "node_id": _ROUTINE_SNAPSHOT_NODE_ID,
                "kind": "artifact",
                "state": "completed",
                "role": "routine_snapshot",
                "outputs": [
                    {
                        "port": "snapshot",
                        "direction": "output",
                        "schema": "RoutineSnapshot",
                        "record_layers": ["graph_record"],
                    },
                    {
                        "port": "semantic_schema_declaration",
                        "direction": "output",
                        "schema": "SemanticSchemaDeclaration",
                        "record_layers": ["graph_record"],
                        "required": False,
                    },
                ],
                # Only the accepted record owns a program. Older decoders
                # expect these mirrors for step-based routines.
                **(
                    {}
                    if self._program
                    else {
                        "snapshot": snapshot_record.value.model_dump(mode="json"),
                        "routine_snapshot_record": snapshot_record.model_dump(mode="json"),
                    }
                ),
            }
        )
        accepted_snapshot = snapshot_record.model_dump(mode="json")
        if self._program:
            # Prevent the journal's compatibility mirror from embedding
            # a second full program and specification in the same event.
            accepted_snapshot["payload"] = {
                "value_ref": "value",
                "content_hash": snapshot_record.value.content_hash,
                "program_sha256": program_digest(self._program),
            }
        self._accept_record(accepted_snapshot)
        for declaration in _snapshot_semantic_declarations(self._routine):
            record = SemanticSchemaDeclarationRecord.model_validate(
                {
                    "record_id": (
                        f"semantic-schema-{declaration.schema_id}-v{declaration.version}"
                    ),
                    "record_kind": "graph_record",
                    "record_type": "semantic_schema_declaration",
                    "schema_version": declaration.version,
                    "producer_node_id": _ROUTINE_SNAPSHOT_NODE_ID,
                    "producer_port": "semantic_schema_declaration",
                    "port": "semantic_schema_declaration",
                    "schema": "SemanticSchemaDeclaration",
                    "value": {
                        **declaration.model_dump(mode="json"),
                        "authority": "routine_snapshot",
                    },
                }
            )
            self._accept_record(record.model_dump(mode="json"))

    def _compile_dynamic_feature_acceptance_requirement(self) -> None:
        if self._dynamic_feature_inputs is None:
            return

        requirement_node_id = "requirement-dynamic-feature-acceptance"
        requirement_record = RequirementRecord.model_validate(
            {
                "record_id": requirement_node_id,
                "record_kind": "graph_record",
                "record_type": "requirement_record",
                "producer_node_id": requirement_node_id,
                "port": "requirement",
                "schema": "RequirementRecord",
                "value": {
                    "id": "dynamic_feature_acceptance",
                    "text": _dynamic_feature_acceptance_text(self._dynamic_feature_inputs),
                    "desc": _dynamic_feature_acceptance_text(self._dynamic_feature_inputs),
                    "priority": "critical",
                    "source": "routine",
                    "version": "initial",
                    "must": True,
                },
            }
        )
        self._node(
            {
                "node_id": requirement_node_id,
                "kind": "requirement",
                "state": "completed",
                "role": "requirement",
                "requirement": requirement_record.value.model_dump(mode="json"),
                "requirement_record": requirement_record.model_dump(mode="json"),
                "outputs": [
                    {
                        "port": "requirement",
                        "direction": "output",
                        "schema": "RequirementRecord",
                        "record_layers": ["graph_record"],
                    }
                ],
            }
        )
        self._accept_record(requirement_record.model_dump(mode="json"))

    def _create_step_gate(self, step: StepConfig, step_index: int) -> str | None:
        if step.gate is None:
            return None

        gate_id = step_graph_node_id("gate", step.id)
        first_task_region = (
            _task_region_id(step, step.tasks[0]) if step.tasks else f"step:{step.id}"
        )
        self._node(
            {
                "node_id": gate_id,
                "kind": "gate",
                "state": "planned",
                "role": "step_gate",
                "task_region_id": first_task_region,
                "step_id": step.id,
                "step_index": step_index,
                "gate": step.gate.model_dump(mode="json"),
                "inputs": [
                    {
                        "port": "routine_snapshot",
                        "direction": "input",
                        "schema": "RoutineSnapshot",
                        "required": True,
                    }
                ],
                "outputs": [
                    {
                        "port": "approval",
                        "direction": "output",
                        "schema": "DecisionRecord",
                        "record_layers": ["graph_record"],
                    }
                ],
            }
        )
        edge_id = self._edge(
            _ROUTINE_SNAPSHOT_NODE_ID,
            "snapshot",
            gate_id,
            "routine_snapshot",
            purpose="routine_snapshot",
        )
        self._bind(edge_id, gate_id, "routine_snapshot", [_ROUTINE_SNAPSHOT_NODE_ID])
        return gate_id

    def _create_planner_head(self, step: StepConfig, step_index: int) -> str:
        planner_id = step_graph_node_id("planner", step.id)
        payload: dict[str, Any] = {
            "node_id": planner_id,
            "kind": "planner",
            "builder_agent": resolve_agent_id(
                "planner", step_agent=step.builder_agent, routine_agent=self._routine.builder_agent
            ),
            "state": "planned",
            "role": "planner",
            "generation_index": 0,
            "session_intent": "retained_planner_session",
            "step_id": step.id,
            "step_index": step_index,
            "title": step.title,
            "step_context": step.step_context,
            "available_tools": step.available_tools,
            "mcp_servers": [server.model_dump(mode="json") for server in (step.mcp_servers or [])],
            "task_context": _planner_task_context(step, self._dynamic_feature_inputs),
            "authority": {
                "allowed_actions": ["submit_patch", "request_clarification"],
                "resource_claims": [{"mode": "graph_write", "scope": "graph"}],
            },
            "inputs": [
                {
                    "port": "routine_snapshot",
                    "direction": "input",
                    "schema": "RoutineSnapshot",
                    "required": True,
                }
            ],
            "outputs": [
                {
                    "port": "graph_patch",
                    "direction": "output",
                    "schema": "GraphPatch",
                    "record_layers": ["graph_record"],
                },
                {
                    "port": "completion",
                    "direction": "output",
                    "schema": "NodeCompletion",
                    "record_layers": ["graph_record"],
                },
            ],
        }
        if self._routine.agent_interaction_contract == "decision-v1":
            payload["semantic_stage"] = "initial_planning"
            payload["authority"] = {
                "allowed_actions": ["submit_records", "request_clarification"],
                "resource_claims": [{"mode": "graph_write", "scope": "graph"}],
            }
            if self._dynamic_feature_inputs is not None:
                payload["inputs"].append(
                    {
                        "port": "requirement_1",
                        "direction": "input",
                        "schema": "RequirementRecord",
                        "required": True,
                    }
                )
            payload["outputs"] = [
                {
                    "port": "decision",
                    "direction": "output",
                    "schema": "DecisionAnswer",
                    "record_layers": ["graph_record"],
                    "required": True,
                }
            ]
        skeleton_id = self._run_config.get("reliable_plan_skeleton_id")
        if isinstance(skeleton_id, str):
            payload.update(
                {
                    "reliable_plan_skeleton_id": skeleton_id,
                    "reliable_plan_one_horizon_authorized": bool(
                        self._run_config.get("reliable_plan_one_horizon_authorized")
                    ),
                    "reliable_plan_remaining_horizons": self._run_config.get(
                        "reliable_plan_remaining_horizons",
                        1 if self._run_config.get("reliable_plan_one_horizon_authorized") else 0,
                    ),
                    "reliable_plan_qualification_evidence_hash": self._run_config.get(
                        "reliable_plan_qualification_evidence_hash"
                    ),
                }
            )
            self._stamp_assignment(payload, "planner")
            max_executions = (self._dynamic_feature_inputs or {}).get(
                "max_planner_executions_per_node"
            )
            if max_executions is not None:
                payload["max_attempts"] = max_executions
        if self._dynamic_feature_inputs is not None:
            payload["dynamic_feature"] = self._dynamic_feature_inputs
        if step.child_routines:
            payload["planner_chain"] = {
                "source": "legacy_parent_child",
                "regions": [
                    {
                        "generation_index": index,
                        "region_label": child.label or child.routine,
                        "child_routine": child.routine,
                    }
                    for index, child in enumerate(step.child_routines)
                ],
            }
            payload["region_label"] = step.child_routines[0].label or step.child_routines[0].routine
        self._node(payload)
        self._bind_routine_snapshot(planner_id)
        if (
            self._routine.agent_interaction_contract == "decision-v1"
            and self._dynamic_feature_inputs is not None
        ):
            requirement_node_id = "requirement-dynamic-feature-acceptance"
            edge_id = self._edge(
                requirement_node_id,
                "requirement",
                planner_id,
                "requirement_1",
                purpose="requirement",
            )
            self._bind(edge_id, planner_id, "requirement_1", [requirement_node_id])
        return planner_id

    def _compile_task(
        self,
        step: StepConfig,
        task: TaskConfig,
        step_index: int,
        task_index: int,
        gate_id: str | None,
    ) -> "_CompiledTask":
        task_region_id = _task_region_id(step, task)
        stem = self._task_stem(step, task, step_index, task_index)
        worker_id = f"worker-{stem}"
        candidate_id_prefix = f"candidate-{stem}-"
        candidate_id = f"{candidate_id_prefix}1"
        entry_node_ids: list[str] = []

        if task.fan_out is None:
            entry_node_id = worker_id
            join_id = None
        else:
            entry_node_id = f"fanout-reader-{stem}"
            join_id = f"fanout-join-{stem}"
            self._create_fanout_reader(entry_node_id, task, task_region_id, step_index, task_index)
            self._create_fanout_join(join_id, task, task_region_id, step_index, task_index)
            entry_node_ids.append(entry_node_id)

        worker_role = "builder"
        self._create_worker(
            worker_id,
            task,
            task_region_id,
            candidate_id,
            step,
            step_index,
            task_index,
            worker_role,
        )
        if task.fan_out is None:
            entry_node_ids.append(worker_id)
        else:
            self._edge(
                entry_node_id,
                "reader_output",
                str(join_id),
                "reader_outputs",
                purpose="fan_out_join",
            )
            self._edge(
                str(join_id),
                "fan_out_inputs",
                worker_id,
                "fan_out_inputs",
                purpose="fan_out_worker_input",
            )

        if gate_id is not None:
            for entry_id in entry_node_ids:
                edge_id = self._edge(gate_id, "approval", entry_id, "approval", purpose="gate")
                self._bind(edge_id, entry_id, "approval", [gate_id])

        self._bind_routine_snapshot(entry_node_id)
        self._compile_context_sources(task, entry_node_id, stem)

        requirement_node_ids = self._compile_requirements(task, worker_id, stem)
        verifier_id = self._create_verifier_if_needed(
            step, task, worker_id, task_region_id, candidate_id, stem
        )
        if verifier_id is not None:
            for requirement_node_id in requirement_node_ids:
                self._bind_requirement(requirement_node_id, verifier_id)

        check_ids = self._compile_checks(
            task.auto_verify.items,
            task.auto_verify.tail_lines,
            self._node_crash_budget(task),
            worker_id,
            task_region_id,
            stem,
            "auto_verify",
        )
        if task.fan_out is not None and task.fan_out.auto_verify is not None:
            check_ids.extend(
                self._compile_checks(
                    task.fan_out.auto_verify.items,
                    task.fan_out.auto_verify.tail_lines,
                    self._node_crash_budget(task),
                    worker_id,
                    task_region_id,
                    stem,
                    "fan_out_auto_verify",
                )
            )

        if self._program and verifier_id:
            for check_index, check_id in enumerate(check_ids):
                self._edge(
                    check_id,
                    "check_result",
                    verifier_id,
                    f"check_result_{check_index}",
                    purpose="mandatory_check",
                )
        terminal_node_ids = check_ids.copy()
        if verifier_id is not None:
            terminal_node_ids.append(verifier_id)
        if not terminal_node_ids:
            terminal_node_ids.append(worker_id)
        if self._task_units:
            self._event(
                "task_unit_declared",
                TaskUnitDeclaredPayload(
                    unit_id=task_region_id,
                    task_region_id=task_region_id,
                    worker_node_id=worker_id,
                    evaluator_node_ids=[
                        *([verifier_id] if verifier_id is not None else []),
                        *check_ids,
                    ],
                    candidate_id_prefix=candidate_id_prefix,
                    revision_budget=max(1, task.retry.max_attempts),
                    crash_budget=DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS,
                ).model_dump(mode="json"),
            )

        # Every executable node needs a base snapshot identity to be leasable —
        # the scheduler defers nodes without one rather than fabricating it.
        executable_node_ids = {
            node_id
            for node_id in {worker_id, verifier_id, *check_ids}
            if node_id is not None and node_id != entry_node_id
        }
        for executable_id in sorted(executable_node_ids):
            self._bind_routine_snapshot(executable_id)
        return _CompiledTask(entry_node_ids=entry_node_ids, terminal_node_ids=terminal_node_ids)

    def _node_crash_budget(self, task: TaskConfig) -> int:
        """The per-node retry budget for crashes.

        A task unit spends `retry.max_attempts` on revisions, so its members get
        the system crash budget, reset on every revision. Without units the
        routine's value keeps its historical meaning as the crash budget.
        """
        if self._task_units:
            return DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS
        return task.retry.max_attempts

    def _create_worker(
        self,
        worker_id: str,
        task: TaskConfig,
        task_region_id: str,
        candidate_id: str,
        step: StepConfig,
        step_index: int,
        task_index: int,
        role: str,
    ) -> None:
        self._node(
            {
                "node_id": worker_id,
                "kind": "worker",
                "state": "planned",
                "role": role,
                "task_region_id": task_region_id,
                "attempt_number": 1,
                "candidate_id": candidate_id,
                "base_snapshot_selection": "run_baseline",
                "execution_id": f"exec-{worker_id}-1",
                "step_id": step.id,
                "step_index": step_index,
                "task_id": task.id,
                "task_index": task_index,
                "title": task.title,
                "task_context": task.task_context,
                "max_attempts": self._node_crash_budget(task),
                "work_mode": task.work_mode,
                "complexity": task.complexity.value,
                "profile": task.profile.value if task.profile is not None else None,
                "builder_agent": resolve_agent_id(
                    "builder", task.builder_agent, step.builder_agent, self._routine.builder_agent
                ),
                "available_tools": task.available_tools or step.available_tools,
                "mcp_servers": [
                    server.model_dump(mode="json")
                    for server in (task.mcp_servers or step.mcp_servers or [])
                ],
                "authority": {
                    "allowed_actions": [
                        "submit_records",
                        "request_clarification",
                        "raise_appeal",
                    ],
                    "resource_claims": [
                        {
                            "mode": "write",
                            "scope": "repo",
                            "paths": _worker_write_paths(task),
                        }
                    ],
                },
                "inputs": [
                    {
                        "port": "routine_snapshot",
                        "direction": "input",
                        "schema": "RoutineSnapshot",
                        "required": True,
                    }
                ],
                "outputs": [
                    {
                        "port": "candidate",
                        "direction": "output",
                        "schema": "ImplementationCandidate",
                        "record_layers": ["output", "file_state"],
                    },
                    {
                        "port": "completion",
                        "direction": "output",
                        "schema": "NodeCompletion",
                        "record_layers": ["graph_record"],
                    },
                ],
                "artifacts": [artifact.model_dump(mode="json") for artifact in task.artifacts],
                "access_mode": "write",
                "effect_contract": "effectful_write",
                # Legacy routines also require checks at pre-staging.
                # Program checks own candidate evaluation. Running them again
                # before staging would discard a failed candidate and prevent
                # its reviewer from receiving the exact mechanical receipts.
                "acceptance_commands": [] if self._program else _worker_acceptance_commands(task),
                "acceptance_command_timeout_seconds": (task.acceptance_command_timeout_seconds),
                "accepted_baseline_failure_fingerprints": (
                    task.accepted_baseline_failure_fingerprints
                ),
                "fan_out": task.fan_out.model_dump(mode="json")
                if task.fan_out is not None
                else None,
            }
        )

    def _create_fanout_reader(
        self,
        reader_id: str,
        task: TaskConfig,
        task_region_id: str,
        step_index: int,
        task_index: int,
    ) -> None:
        fan_out = task.fan_out
        if fan_out is None:
            return
        self._node(
            {
                "node_id": reader_id,
                "kind": "planner",
                "builder_agent": resolve_agent_id(
                    "planner",
                    task.builder_agent,
                    self._routine.steps[step_index].builder_agent,
                    self._routine.builder_agent,
                ),
                "profile": task.profile.value if task.profile is not None else None,
                "state": "planned",
                "role": "fan_out_reader",
                "task_region_id": task_region_id,
                "attempt_number": 1,
                "candidate_id": f"fanout-inputs-{_slug(task_region_id)}",
                "execution_id": f"exec-{reader_id}-1",
                "step_index": step_index,
                "task_index": task_index,
                "fan_out": fan_out.model_dump(mode="json"),
                "authority": {
                    "allowed_actions": ["submit_records", "request_clarification"],
                    "resource_claims": [
                        {"mode": "read", "scope": "repo", "paths": [fan_out.input_glob]}
                    ],
                },
                "inputs": [
                    {
                        "port": "routine_snapshot",
                        "direction": "input",
                        "schema": "RoutineSnapshot",
                        "required": True,
                    }
                ],
                "outputs": [
                    {
                        "port": "reader_output",
                        "direction": "output",
                        "schema": "FanOutInputs",
                        "record_layers": ["output"],
                    }
                ],
            }
        )

    def _create_fanout_join(
        self,
        join_id: str,
        task: TaskConfig,
        task_region_id: str,
        step_index: int,
        task_index: int,
    ) -> None:
        fan_out = task.fan_out
        if fan_out is None:
            return
        self._node(
            {
                "node_id": join_id,
                "kind": "planner",
                "builder_agent": resolve_agent_id(
                    "planner",
                    task.builder_agent,
                    self._routine.steps[step_index].builder_agent,
                    self._routine.builder_agent,
                ),
                "profile": task.profile.value if task.profile is not None else None,
                "state": "planned",
                "role": "fan_out_join",
                "task_region_id": task_region_id,
                "attempt_number": 1,
                "candidate_id": f"fanout-joined-{_slug(task_region_id)}",
                "execution_id": f"exec-{join_id}-1",
                "step_index": step_index,
                "task_index": task_index,
                "fan_out": fan_out.model_dump(mode="json"),
                "authority": {
                    "allowed_actions": ["submit_records", "request_clarification"],
                    "resource_claims": [{"mode": "read", "scope": "repo", "paths": ["."]}],
                },
                "inputs": [
                    {
                        "port": "reader_outputs",
                        "direction": "input",
                        "schema": "FanOutInputs",
                        "required": True,
                    }
                ],
                "outputs": [
                    {
                        "port": "fan_out_inputs",
                        "direction": "output",
                        "schema": "FanOutJoinedInputs",
                        "record_layers": ["output"],
                    }
                ],
            }
        )

    def _compile_requirements(
        self,
        task: TaskConfig,
        worker_id: str,
        stem: str,
    ) -> list[str]:
        requirement_node_ids: list[str] = []
        for requirement in task.requirements:
            requirement_id = f"requirement-{stem}-{_slug(requirement.id)}"
            # Legacy readers have two display mirrors of the same requirement.
            # Keep large text only on the typed record, with ample headroom
            # for envelope metadata and the record's identifiers.
            compact = len(json.dumps(requirement.desc, ensure_ascii=False).encode()) > (
                MAX_EVENT_ENVELOPE_BYTES // 8
            )
            requirement_record = RequirementRecord.model_validate(
                {
                    "record_id": requirement_id,
                    "record_kind": "graph_record",
                    "record_type": "requirement_record",
                    "producer_node_id": requirement_id,
                    "port": "requirement",
                    "schema": "RequirementRecord",
                    "value": {
                        "id": requirement.id,
                        "text": requirement.desc,
                        "desc": None if compact else requirement.desc,
                        "priority": requirement.priority.value,
                        "source": "routine",
                        "version": "initial",
                        "must": requirement.must,
                    },
                    **(
                        {"payload": {"id": requirement.id, "value_ref": "value"}} if compact else {}
                    ),
                }
            )
            self._node(
                {
                    "node_id": requirement_id,
                    "kind": "requirement",
                    "state": "completed",
                    "role": "requirement",
                    "requirement": requirement_record.value.model_dump(
                        mode="json", exclude={"text", "desc"} if compact else None
                    ),
                    "requirement_record": requirement_record.model_dump(mode="json"),
                    "outputs": [
                        {
                            "port": "requirement",
                            "direction": "output",
                            "schema": "RequirementRecord",
                            "record_layers": ["graph_record"],
                        }
                    ],
                }
            )
            self._accept_record(requirement_record.model_dump(mode="json"))
            self._bind_requirement(requirement_id, worker_id)
            requirement_node_ids.append(requirement_id)
        return requirement_node_ids

    def _bind_requirement(self, requirement_node_id: str, target_node_id: str) -> None:
        port = f"requirement_{_slug(requirement_node_id)}"
        edge_id = self._edge(
            requirement_node_id,
            "requirement",
            target_node_id,
            port,
            purpose="requirement",
        )
        self._bind(edge_id, target_node_id, port, [requirement_node_id])

    def _create_verifier_if_needed(
        self,
        step: StepConfig,
        task: TaskConfig,
        worker_id: str,
        task_region_id: str,
        candidate_id: str,
        stem: str,
    ) -> str | None:
        if not task.verifier.rubric:
            return None

        verifier_id = f"verifier-{stem}"
        template = task.verifier.submission_template.model_dump(mode="json")
        verifier_servers = [
            server.model_dump(mode="json")
            for server in (task.mcp_servers or step.mcp_servers or [])
            if server.include_verifier
        ]
        if self._program:
            template["minimum_grades"] = {
                r.id: minimum_grade(r.priority.value) for r in task.requirements
            }
        self._node(
            {
                "node_id": verifier_id,
                "kind": "verifier",
                "state": "planned",
                "role": "verifier",
                "objective": task.task_context.strip() or task.title,
                "task_region_id": task_region_id,
                "attempt_number": 1,
                "base_snapshot_selection": "candidate_under_test",
                "execution_id": f"exec-{verifier_id}-1",
                **({"mcp_servers": verifier_servers} if verifier_servers else {}),
                "max_attempts": self._node_crash_budget(task),
                "verifier_agent": resolve_agent_id(
                    "verifier",
                    task.verifier_agent,
                    step.verifier_agent,
                    self._routine.verifier_agent,
                ),
                "profile": task.profile.value if task.profile is not None else None,
                "rubric": [item.model_dump(mode="json") for item in task.verifier.rubric],
                "submission_template": template,
                "authority": {
                    "allowed_actions": ["submit_records", "raise_appeal"],
                    "resource_claims": [{"mode": "read", "scope": "repo", "paths": ["."]}],
                },
                "inputs": [
                    {
                        "port": "routine_snapshot",
                        "direction": "input",
                        "schema": "RoutineSnapshot",
                        "required": True,
                    },
                    {
                        "port": "candidate_under_test",
                        "direction": "input",
                        "schema": "ImplementationCandidate",
                        "required": True,
                    },
                ],
                "outputs": [
                    {
                        "port": "verification_report",
                        "direction": "output",
                        "schema": "VerificationReport",
                        "record_layers": ["output", "graph_record"],
                    }
                ],
            }
        )
        self._edge(
            worker_id,
            "candidate",
            verifier_id,
            "candidate_under_test",
            purpose="candidate_verification",
        )
        # §20.4: downstream consumers bind to the accepted file-state record.
        # Optional (required=False) in v1: binding happens when the boundary
        # produces a record; pure-kernel paths without a boundary still verify.
        self._edge(
            worker_id,
            "file_state",
            verifier_id,
            "file_state",
            purpose="file_state_consumption",
            required=False,
        )
        return verifier_id

    def _compile_checks(
        self,
        items: list[AutoVerifyItemConfig],
        tail_lines: int,
        max_attempts: int,
        worker_id: str,
        task_region_id: str,
        stem: str,
        source: str,
    ) -> list[str]:
        check_ids: list[str] = []
        for index, item in enumerate(items):
            check_id = f"check-{stem}-{_slug(source)}-{_slug(item.id)}"
            self._node(
                {
                    "node_id": check_id,
                    "kind": "check",
                    "state": "planned",
                    "role": source,
                    "task_region_id": task_region_id,
                    "attempt_number": 1,
                    "base_snapshot_selection": "candidate_under_test",
                    "execution_id": f"exec-{check_id}-1",
                    "max_attempts": max_attempts,
                    "check_index": index,
                    "command_definition": {
                        "id": item.id,
                        "cmd": item.cmd,
                        "must": item.must,
                        "tail_lines": tail_lines,
                        "source": source,
                    },
                    "authority": {
                        "allowed_actions": ["submit_records"],
                        "resource_claims": [{"mode": "read", "scope": "repo", "paths": ["."]}],
                    },
                    "inputs": [
                        {
                            "port": "candidate_under_test",
                            "direction": "input",
                            "schema": "ImplementationCandidate",
                            "required": True,
                        }
                    ],
                    "outputs": [
                        {
                            "port": "check_result",
                            "direction": "output",
                            "schema": "CheckResult",
                            "record_layers": ["output", "graph_record"],
                        }
                    ],
                }
            )
            self._edge(
                worker_id,
                "candidate",
                check_id,
                "candidate_under_test",
                purpose=source,
            )
            self._edge(
                worker_id,
                "file_state",
                check_id,
                "file_state",
                purpose="file_state_consumption",
                required=False,
            )
            check_ids.append(check_id)
        return check_ids

    def _compile_context_sources(self, task: TaskConfig, entry_node_id: str, stem: str) -> None:
        for index, source in enumerate(task.context_from):
            context_node_id = f"context-{stem}-{index}-{_slug(source.as_name or source.artifact)}"
            artifact_record_id = f"artifact-reference-{stem}-{index}"
            artifact_record = ArtifactReferenceRecord.model_validate(
                {
                    "record_id": artifact_record_id,
                    "record_kind": "graph_record",
                    "record_type": "artifact_reference",
                    "producer_node_id": context_node_id,
                    "port": "artifact",
                    "schema": "ContextArtifact",
                    "value": {
                        "artifact_id": source.as_name or source.artifact,
                        "artifact_type": "context_source",
                        "uri": source.artifact,
                        "summary": source.critical,
                        "source_record_ids": [],
                        "required": source.required,
                        "section": source.section,
                        "max_tokens": source.max_tokens,
                        "summarize": source.summarize,
                        "summarize_model": source.summarize_model,
                    },
                }
            )
            self._node(
                {
                    "node_id": context_node_id,
                    "kind": "artifact",
                    "state": "completed",
                    "role": "context_source",
                    "context_source": source.model_dump(mode="json", by_alias=True),
                    "outputs": [
                        {
                            "port": "artifact",
                            "direction": "output",
                            "schema": "ContextArtifact",
                            "record_layers": ["graph_record"],
                        }
                    ],
                    "artifact_reference_record": artifact_record.model_dump(mode="json"),
                }
            )
            self._accept_record(artifact_record.model_dump(mode="json"))
            port = f"context_{index}"
            edge_id = self._edge(
                context_node_id,
                "artifact",
                entry_node_id,
                port,
                purpose="context_dependency",
                required=source.required,
            )
            if source.required:
                self._bind(edge_id, entry_node_id, port, [artifact_record_id])

    def _bind_routine_snapshot(self, node_id: str) -> None:
        edge_id = self._edge(
            _ROUTINE_SNAPSHOT_NODE_ID,
            "snapshot",
            node_id,
            "routine_snapshot",
            purpose="routine_snapshot",
        )
        self._bind(edge_id, node_id, "routine_snapshot", [_ROUTINE_SNAPSHOT_RECORD_ID])

    def _node(self, payload: dict[str, Any]) -> None:
        payload.setdefault("run_id", self._run_id)
        payload.setdefault("cache_authority_hash", self._cache_authority_hash)
        region_id = payload.get("task_region_id")
        owner = self._task_owners.get(region_id) if isinstance(region_id, str) else None
        if owner is not None:
            payload.update(step_id=owner[0], task_id=owner[1], title=owner[2])
            if self._program:
                if payload["kind"] == "worker":
                    payload["inputs"].extend(
                        {
                            "port": f"inspection_{i}",
                            "direction": "input",
                            "schema": "SemanticArtifact",
                            "required": True,
                        }
                        for i, _ in enumerate(self._inspection_inputs.get(str(region_id), []))
                    )
                if payload["kind"] == "worker" and payload["task_index"] > 0:
                    payload["base_snapshot_selection"] = "latest_accepted"
                if payload["kind"] == "check":
                    name = payload["command_definition"]["id"]
                    check = self._program["commands"][name]
                    payload["command_definition"] = {
                        "id": name,
                        "argv": check["argv"],
                        "must": True,
                        "timeout_seconds": min(check["timeout_seconds"], self._program["timeout"]),
                    }
        if payload.get("kind") in {"worker", "verifier", "check", "planner", "join"}:
            payload.setdefault("base_snapshot_selection", "run_baseline")
        self._event(
            "node_created",
            NodeCreatedPayload.model_validate(payload).model_dump(mode="json"),
        )

    def _edge(
        self,
        from_node_id: str,
        from_port: str,
        to_node_id: str,
        to_port: str,
        *,
        purpose: str,
        required: bool = True,
        dependency_type: str = "input_binding",
    ) -> str:
        edge_id = (
            f"edge-{_slug(from_node_id)}-{_slug(from_port)}-to-{_slug(to_node_id)}-{_slug(to_port)}"
        )
        payload: dict[str, Any] = {
            "edge_id": edge_id,
            "from_node_id": from_node_id,
            "from_port": from_port,
            "to_node_id": to_node_id,
            "to_port": to_port,
            "required": required,
            "purpose": purpose,
            "dependency_type": dependency_type,
        }
        selector = _selector_for_edge_port(from_port)
        if dependency_type == "input_binding" and selector is not None:
            payload["accepted_record_selector"] = selector
        self._event("edge_created", payload)
        return edge_id

    def _bind(
        self,
        edge_id: str,
        to_node_id: str,
        to_port: str,
        record_ids: list[str],
    ) -> None:
        self._event(
            "input_bound",
            {
                "edge_id": edge_id,
                "to_node_id": to_node_id,
                "to_port": to_port,
                "record_ids": record_ids,
                "bound_at_position": 0,
            },
        )

    def _accept_record(self, payload: dict[str, Any]) -> None:
        self._event("output_record_accepted", payload)

    def _event(self, event_type: str, payload: dict[str, Any]) -> None:
        self._events.append(
            EventEnvelope(
                event_id=self._id_gen.next_id("event"),
                run_id=self._run_id,
                position=-1,
                event_type=event_type,
                schema_version=1,
                actor=Actor(kind=ActorKind.CONTROLLER),
                causation_id="compile_routine",
                correlation_id=_correlation_id(payload),
                timestamp=self._clock.now(),
                payload=payload,
            )
        )

    def _task_stem(
        self,
        step: StepConfig,
        task: TaskConfig,
        step_index: int,
        task_index: int,
    ) -> str:
        base = _task_stem(step, task)
        if self._stem_counts.get(base, 0) <= 1:
            return base
        return f"{step_index + 1:02d}-{base}-{task_index + 1:02d}"


class _CompiledTask:
    def __init__(self, entry_node_ids: list[str], terminal_node_ids: list[str]) -> None:
        self.entry_node_ids = entry_node_ids
        self.terminal_node_ids = terminal_node_ids


_ROUTINE_SNAPSHOT_NODE_ID = "routine-snapshot"
_ROUTINE_SNAPSHOT_RECORD_ID = "routine-snapshot-record"
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_RUNTIME_TEMPLATE_VARIABLES = frozenset(
    {
        "item_path",
        "item_stem",
        "item_content",
        "output_path",
    }
)


def resolve_routine_inputs(
    routine: RoutineConfig,
    run_config: dict[str, Any],
) -> RoutineConfig:
    """Resolve run inputs once, before routine-authored values become graph facts.

    Runtime-owned fan-out placeholders remain literal even if an operator happens
    to provide a run input with the same name. Unknown placeholders are retained by
    ``resolve_plain_variables`` for the later runtime that owns them.
    """
    if not run_config or routine.graph:
        return routine
    variables = {
        key: value for key, value in run_config.items() if key not in _RUNTIME_TEMPLATE_VARIABLES
    }

    def resolve(value: Any) -> Any:
        if isinstance(value, str):
            return resolve_plain_variables(value, variables)
        if isinstance(value, list):
            return [resolve(item) for item in cast(list[Any], value)]
        if isinstance(value, dict):
            return {key: resolve(item) for key, item in cast(dict[str, Any], value).items()}
        return value

    return RoutineConfig.model_validate(resolve(routine.model_dump(mode="json", by_alias=True)))


def _task_region_id(step: StepConfig, task: TaskConfig) -> str:
    return task_region_id(step.id, task.id)


def _task_stem(step: StepConfig, task: TaskConfig) -> str:
    return f"{_slug(step.id)}-{_slug(task.id)}"


def _task_stem_counts(routine: RoutineConfig) -> dict[str, int]:
    counts: dict[str, int] = {}
    for step in routine.steps:
        for task in step.tasks:
            stem = _task_stem(step, task)
            counts[stem] = counts.get(stem, 0) + 1
    return counts


def _dynamic_feature_inputs(
    routine: RoutineConfig,
    run_config: dict[str, Any],
) -> dict[str, Any] | None:
    if routine.graph or routine.id != "dynamic-graph-feature":
        return None

    selected: dict[str, Any] = {}
    batch_commands = RequiredBatchCommandPolicy.model_validate(
        {
            key: run_config[key]
            for key in RequiredBatchCommandPolicy.model_fields
            if key in run_config
        }
    )
    if batch_commands.has_declared_commands:
        selected["required_batch_commands"] = batch_commands.normalized_commands
    for key in (
        "feature_spec_path",
        "feature_spec_content",
        "feature_spec_content_source",
        "acceptance_command",
        "acceptance_command_timeout_seconds",
        "hidden_oracle_command",
        "patch_budget",
        "gap_policy_profile",
        "max_rejected_plan_proposals_per_planner",
        "max_planner_executions_per_node",
    ):
        value = run_config.get(key)
        if key == "feature_spec_content" and isinstance(value, str):
            selected[key] = _compact_text(value, max_chars=8000)
        elif value is not None:
            selected[key] = _json_safe(value)

    timeout = selected.get("acceptance_command_timeout_seconds", 180.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("acceptance_command_timeout_seconds must be numeric")
    if timeout <= 0 or timeout > 3600:
        raise ValueError(
            "acceptance_command_timeout_seconds must be greater than 0 and at most 3600"
        )
    selected["acceptance_command_timeout_seconds"] = float(timeout)

    selected.setdefault("hidden_oracle_command", "")
    selected.setdefault("patch_budget", 8)
    selected.setdefault("gap_policy_profile", "standard")
    limits = ReliablePlanRuntimeLimits.model_validate(
        {key: selected[key] for key in ReliablePlanRuntimeLimits.model_fields if key in selected}
    )
    selected.update(limits.model_dump(mode="json", exclude_none=True))
    return selected


def _dynamic_feature_acceptance_text(dynamic_feature: dict[str, Any]) -> str:
    parts: list[str] = []
    path = dynamic_feature.get("feature_spec_path")
    content = dynamic_feature.get("feature_spec_content")
    command = dynamic_feature.get("acceptance_command")
    if isinstance(path, str) and path.strip():
        parts.append(f"Feature specification at {path.strip()} must be satisfied.")
    elif isinstance(content, str) and content.strip():
        parts.append(_compact_text(content.strip(), max_chars=4000))
    if isinstance(command, str) and command.strip():
        parts.append(f"Acceptance command: {command.strip()}")
    return " ".join(parts) or "Dynamic feature acceptance criteria must be satisfied."


def _worker_write_paths(task: TaskConfig) -> list[str]:
    paths: list[str] = []
    # Artifacts identify deliverables, while implementation_paths identify
    # supporting source and test files needed to produce those deliverables.
    # Both become lease authority so a task need not over-broaden its claim to
    # the whole repository merely to add a helper alongside its output.
    candidates = [*(artifact.path for artifact in task.artifacts), *task.implementation_paths]
    for path in candidates:
        normalized = _repo_relative_path(path)
        if normalized is not None and normalized not in paths:
            paths.append(normalized)
    if candidates and not paths:
        raise ValueError("task declares implementation/artifact paths but none are repo-relative")
    return paths or ["."]


def _worker_acceptance_commands(task: TaskConfig) -> list[str]:
    """Return required routine checks in stable order without duplicates."""
    items = list(task.auto_verify.items)
    if task.fan_out is not None and task.fan_out.auto_verify is not None:
        items.extend(task.fan_out.auto_verify.items)
    commands: list[str] = []
    seen: set[str] = set()
    for item in items:
        command = item.cmd.strip()
        if not item.must or command in seen:
            continue
        seen.add(command)
        commands.append(command)
    return commands


def _selector_for_edge_port(port: str) -> dict[str, Any] | None:
    if port == "semantic_artifact":
        return {"record_type": "semantic_artifact", "schema": "SemanticArtifact"}
    if port in {"snapshot", "routine_snapshot"}:
        return {"record_type": "routine_snapshot", "schema": "RoutineSnapshot"}
    if port == "run_context":
        return {"record_type": "run_context", "schema": "RunContext"}
    if port == "candidate":
        return {"record_type": "candidate", "schema": "ImplementationCandidate"}
    if port == "file_state":
        return {"record_type": "file_state", "schema": "FileStateRecord"}
    if port == "approval":
        return {"record_type": "decision_record", "schema": "DecisionRecord"}
    if port in {"requirement", "requirement_record"}:
        return {"record_type": "requirement_record", "schema": "RequirementRecord"}
    if port in {"artifact", "artifact_reference"}:
        return {"record_type": "artifact_reference", "schema": "ContextArtifact"}
    if port in {"reader_output", "fan_out_inputs"}:
        return None
    return None


def _validate_compiled_graph_structure(events: list[EventEnvelope]) -> None:
    nodes: dict[str, dict[str, Any]] = {}
    for event in events:
        if event.event_type != "node_created":
            continue
        node_id = str(event.payload["node_id"])
        previous = nodes.get(node_id)
        if previous is not None:
            owners = [
                (node.get("step_id"), node.get("task_id")) for node in (previous, event.payload)
            ]
            raise ValueError(f"duplicate graph node {node_id!r} generated for owners {owners!r}")
        nodes[node_id] = event.payload
    identities: dict[str, tuple[str, str | None]] = {}
    for node_id, payload in nodes.items():
        error = validate_node_payload(payload)
        if error is not None:
            raise ValueError(f"compiled graph structural validation failed: {error}")
        kind = payload.get("kind")
        role = payload.get("role")
        if not isinstance(kind, str):
            raise ValueError(f"compiled node {node_id} has no kind")
        contract = DEFAULT_NODE_CONTRACTS.contract_for(
            kind,
            role if isinstance(role, str) else None,
        )
        if contract is None:
            raise ValueError(f"compiled node {node_id} has unknown kind: {kind}")
        identities[node_id] = (contract.node_type, role if isinstance(role, str) else None)

    for event in events:
        if event.event_type != "edge_created":
            continue
        edge = event.payload
        source_id = edge.get("from_node_id")
        target_id = edge.get("to_node_id")
        if not isinstance(source_id, str) or source_id not in identities:
            raise ValueError(f"compiled edge has unknown source node: {source_id}")
        if not isinstance(target_id, str) or target_id not in identities:
            raise ValueError(f"compiled edge has unknown target node: {target_id}")
        source_kind, source_role = identities[source_id]
        target_kind, target_role = identities[target_id]
        error = validate_edge_payload(
            edge,
            source_kind=source_kind,
            source_role=source_role,
            target_kind=target_kind,
            target_role=target_role,
        )
        if error is not None:
            raise ValueError(f"compiled graph structural validation failed: {error}")


def _repo_relative_path(path: str) -> str | None:
    if not path or path.startswith("/"):
        return None
    normalized = posixpath.normpath(path)
    if normalized == "." or normalized == ".." or normalized.startswith("../"):
        return None
    return normalized


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def _compact_text(value: str, *, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return f"{value[:max_chars]}\n\n[truncated at {max_chars} characters]"


def _planner_task_context(
    step: StepConfig,
    dynamic_feature_inputs: dict[str, Any] | None,
) -> str:
    pieces = [step.step_context or ""]
    if dynamic_feature_inputs is not None:
        pieces.append(
            "\n".join(
                [
                    "Dynamic feature inputs:",
                    f"- feature_spec_path: {dynamic_feature_inputs.get('feature_spec_path', '')}",
                    "- feature_spec_content: available through the bound routine snapshot",
                    f"- acceptance_command: {dynamic_feature_inputs.get('acceptance_command', '')}",
                    "- hidden_oracle_binding: dynamic_feature_hidden_oracle"
                    if dynamic_feature_inputs.get("hidden_oracle_command")
                    else "- hidden_oracle_binding: none",
                    f"- patch_budget: {dynamic_feature_inputs.get('patch_budget', '')}",
                    f"- gap_policy_profile: {dynamic_feature_inputs.get('gap_policy_profile', '')}",
                    "Plan worker, verifier, gap-analysis, corrective-work, and final "
                    "invariant regions that are grounded in these inputs.",
                ]
            )
        )
    return "\n\n".join(piece.strip() for piece in pieces if piece.strip())


def _routine_content_hash(routine: RoutineConfig) -> str:
    content = routine.model_dump(mode="json", by_alias=True)
    # Omission has always meant the legacy interaction.  Keep its established
    # hash stable instead of allowing the newly declared default to rewrite all
    # historical routine identities.
    if content.get("agent_interaction_contract") is None:
        content.pop("agent_interaction_contract", None)
    canonical = json.dumps(
        content,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _snapshot_semantic_declarations(
    routine: RoutineConfig,
) -> list[SemanticArtifactSchemaConfig]:
    """Add generated decision artifacts exactly once and reject identity conflicts."""
    declarations = list(routine.semantic_artifact_schemas)
    if isinstance(routine.graph, CodingProgram):
        return delivery_contracts()
    if routine.graph:
        return [
            SemanticArtifactSchemaConfig(
                schema_id=key,
                version=1,
                semantic_role=contract.meaning,
                json_schema=contract.json_schema,
            )
            for key, contract in routine.graph.contracts.items()
        ]
    if routine.agent_interaction_contract != "decision-v1":
        return declarations
    for builtin in (decision_plan_declaration(), verification_judgment_declaration()):
        identity = (builtin.schema_id, builtin.version)
        claimed = [
            declaration
            for declaration in declarations
            if (declaration.schema_id, declaration.version) == identity
        ]
        if not claimed:
            declarations.append(builtin)
            continue
        if any(
            declaration.model_dump(mode="json") != builtin.model_dump(mode="json")
            for declaration in claimed
        ):
            raise ValueError(
                "routine semantic schema conflicts with generated built-in "
                f"{builtin.schema_id}@{builtin.version}"
            )
    return declarations


def expand_proposal(
    projection: GraphProjection, run_id: str, record: SemanticArtifactRecord
) -> list[tuple[str, dict[str, Any]]]:
    """Turn one validated choice into graph facts in its accepting transaction."""
    definition = delivery_definition(projection)
    if not definition or record.value.schema_id not in {"proposal", "integration", "audit"}:
        return []
    if record.value.schema_id == "audit" and not definition.get("audit_replanning"):
        return []
    prior = accepted_work(projection, definition)
    preset = CodingProgram.model_validate(definition["definition"])
    follow_up = None
    if record.value.schema_id != "proposal":
        follow_up = after_review(projection, definition, prior, record)
        if follow_up is None:
            return []
    report_id = None
    if prior:
        facts = task_units_view(projection)[task_region_id("delivery", prior[-1].key)]
        (report_id,) = [
            r.record_id
            for r in output_record_payloads_view(projection).values()
            if isinstance(r, VerificationReportRecord)
            and r.producer_node_id in facts.unit.evaluator_node_ids
            and r.candidate_record_id == facts.latest_candidate_record_id
            and r.outcome == "passed"
        ]
    factory = _Compiler(
        RoutineConfig(id="instance", name="Accepted work", graph=preset),
        FakeClock(),
        SequentialIdGenerator(),
        run_id,
        None,
        None,
        {
            "feature_spec_content": definition["specification"],
            "_program_commands": definition["commands"],
            "acceptance_command_timeout_seconds": definition["timeout"],
        },
        task_units=True,
        frozen_program=definition,
    )
    if follow_up:
        operations = factory.follow_up(follow_up, prior[-1], report_id)
    else:
        proposal = CodingProposal.model_validate(record.value.content)
        preset.validate_work(proposal.work, prior, finish=proposal.finish)
        operations = factory.expand(
            proposal.work,
            len(prior),
            proposal.finish,
            report_id,
            audit_key(projection, definition, [*prior, proposal.work]),
        )
    patch_id = f"proposal-{record.record_id}"
    result: list[tuple[str, dict[str, Any]]] = []
    for event in operations:
        payload = dict(event.payload)
        if event.event_type == "node_created":
            if node_payload_view(projection, payload["node_id"]) or validate_node_payload(payload):
                raise ValueError(f"invalid or repeated instance {payload['node_id']}")
            payload["patch_id"] = patch_id
        if event.event_type == "edge_created":
            payload["patch_id"] = patch_id
        result.append((event.event_type, payload))
    return [
        (
            "graph_patch_accepted",
            {
                "patch_id": patch_id,
                "actor_role": "planner",
                "proposed_by_node_id": record.producer_node_id,
                "operation_key": record.record_id,
                "operation_fingerprint": program_digest(result),
            },
        ),
        *result,
    ]


def _cache_authority_policy(routine: RoutineConfig) -> CacheAuthorityPolicy:
    config = routine.file_state_policy
    if config is None:
        return CacheAuthorityPolicy(
            tool_cache_patterns=BUILTIN_TOOL_CACHE_PATTERNS,
            secret_name_patterns=BUILTIN_SECRET_NAME_PATTERNS,
            secret_entropy_threshold=BUILTIN_SECRET_ENTROPY_THRESHOLD,
        )
    return CacheAuthorityPolicy(
        declarations=tuple(
            CacheAuthorityDeclaration(
                pattern=item.pattern,
                classification=item.classification,
                source_kinds=tuple(item.source_kinds),
                rule=item.rule,
                origin=item.origin,
                retention=item.retention,
            )
            for item in config.declarations
        ),
        scan_budget=CacheScanBudget(
            max_entries=config.scan_budget.max_entries,
            max_bytes=config.scan_budget.max_bytes,
        ),
        tool_cache_patterns=BUILTIN_TOOL_CACHE_PATTERNS,
        secret_name_patterns=BUILTIN_SECRET_NAME_PATTERNS,
        secret_entropy_threshold=BUILTIN_SECRET_ENTROPY_THRESHOLD,
    )


def _slug(value: str) -> str:
    stripped = _SLUG_RE.sub("-", value.strip()).strip("-._").lower()
    return stripped or "item"


def _correlation_id(payload: dict[str, Any]) -> str | None:
    node_id = payload.get("node_id")
    if isinstance(node_id, str):
        return node_id
    edge_id = payload.get("edge_id")
    if isinstance(edge_id, str):
        return edge_id
    return None
