"""Behavioral coverage for decision-v1 initial planning."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from functools import cache
from typing import Any, cast
import hashlib
import json

import pytest
from pydantic import ValidationError

from orchestrator.config import RoutineConfig
from orchestrator.graph import (
    Actor,
    ActorKind,
    DECISION_PLAN_SCHEMA_ID,
    DiscoveryBrief,
    FakeClock,
    ImplementationPlan,
    PatchCommandContext,
    SequentialIdGenerator,
    apply_command,
    build_projection,
    compile_routine,
    compile_discovery_brief,
    compile_implementation_plan,
    node_kinds_view,
    node_payload_view,
    requirements_for_node_view,
    reduce_event,
    resolve_decision_applicability,
    resolve_discovery_brief_context,
    resolve_implementation_plan_context,
    ResolvedDiscoveryBriefContext,
    ResolvedImplementationPlanContext,
    ImplementationPlanCompilation,
)
from orchestrator.graph_runtime import GraphDispatchContext
from orchestrator.graph_runtime.dispatch import _submission_contract
from orchestrator.graph_runtime.prompts import _prompt_for_node
from orchestrator.runners import validate_submission_arguments


def test_discovery_brief_family_has_one_graph_owner_and_compatibility_exports() -> None:
    assert ResolvedDiscoveryBriefContext.__module__ == "orchestrator.graph.discovery_brief"
    assert resolve_discovery_brief_context.__module__ == "orchestrator.graph.discovery_brief"
    assert compile_discovery_brief.__module__ == "orchestrator.graph.discovery_brief"


@pytest.mark.graph_qualification
def test_initial_discovery_schema_and_receipt_bind_only_supplied_paths() -> None:
    context = _initial_context()
    contract = _submission_contract(context)
    assert contract is not None
    schema = contract.outputs[0].content_json_schema
    assert schema is not None
    assert "focus" not in schema["properties"]
    assert schema["properties"]["paths_to_inspect"]["items"]["enum"] == ["docs/spec.md"]
    answer = {
        "questions": ["Which parser owns the implementation?"],
        "rationale": "Inspect the exact supplied specification before planning.",
        "paths_to_inspect": ["docs/spec.md"],
    }
    validate_submission_arguments(contract, {"outputs": {"decision": answer}})
    compilation = compile_discovery_brief(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="path-bound-request",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    assert compilation.decision_record.value.answer["paths_to_inspect"] == ["docs/spec.md"]
    # A revision of the bound requirement must refuse this answer before staging.
    assert "dynamic_feature_acceptance" in compilation.read_set
    assert (
        compilation.decision_record.value.answer_schema_sha256
        == "sha256:"
        + hashlib.sha256(
            json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
    )
    for invalid in (["Preserve all inputs and create the required file."], ["../outside.md"]):
        with pytest.raises(ValueError, match="not one of"):
            validate_submission_arguments(
                contract, {"outputs": {"decision": {**answer, "paths_to_inspect": invalid}}}
            )
        with pytest.raises(ValueError, match="outside supplied paths"):
            compile_discovery_brief(
                context.graph_projection,
                node_id=context.node_id,
                decision_request_id="path-bound-request",
                base_graph_position=context.graph_position,
                answer={**answer, "paths_to_inspect": invalid},
            )


@pytest.mark.graph_qualification
def test_initial_discovery_rejects_obsolete_focus_instead_of_silently_defaulting() -> None:
    with pytest.raises(ValidationError, match="focus"):
        DiscoveryBrief.model_validate(
            {
                "questions": ["Which parser?"],
                "rationale": "Read the supplied paths.",
                "focus": ["docs/spec.md"],
            }
        )


@pytest.mark.parametrize("paths", [None, []])
@pytest.mark.graph_qualification
def test_embedded_discovery_has_no_invented_selectable_path(paths: list[str] | None) -> None:
    context = _initial_context(feature_spec_path=None)
    resolved = resolve_discovery_brief_context(context.graph_projection, context.node_id)
    assert resolved.scope_choices == ()
    contract = _submission_contract(context)
    assert contract is not None
    schema = contract.outputs[0].content_json_schema
    assert schema is not None
    assert schema["properties"]["paths_to_inspect"]["maxItems"] == 0
    answer: dict[str, Any] = {
        "questions": ["Which parser owns this feature?"],
        "rationale": "Read the supplied embedded specification.",
    }
    if paths is not None:
        answer["paths_to_inspect"] = paths
    validate_submission_arguments(contract, {"outputs": {"decision": answer}})
    compilation = compile_discovery_brief(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="embedded-request",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    created = [op["node"] for op in compilation.ops if op["op"] == "create_node"]
    assert created[0]["scope"] == "embedded feature specification"
    with pytest.raises(ValueError, match="expected to be empty"):
        validate_submission_arguments(
            contract,
            {
                "outputs": {
                    "decision": {**answer, "paths_to_inspect": ["embedded feature specification"]}
                }
            },
        )


def test_implementation_plan_family_has_one_graph_owner_and_compatibility_exports() -> None:
    assert ResolvedImplementationPlanContext.__module__ == "orchestrator.graph.implementation_plan"
    assert ImplementationPlanCompilation.__module__ == "orchestrator.graph.implementation_plan"
    assert (
        resolve_implementation_plan_context.__module__ == "orchestrator.graph.implementation_plan"
    )
    assert compile_implementation_plan.__module__ == "orchestrator.graph.implementation_plan"


def _decision_routine() -> RoutineConfig:
    return RoutineConfig.model_validate(
        {
            "id": "dynamic-graph-feature",
            "name": "Decision planning",
            "agent_interaction_contract": "decision-v1",
            "semantic_artifact_schemas": [
                {
                    "schema_id": "custom.descriptive-plan",
                    "version": 1,
                    "semantic_role": "implementation_plan",
                    "json_schema": {
                        "type": "object",
                        "properties": {"checks": {"type": "array"}},
                    },
                }
            ],
            "steps": [
                {
                    "id": "plan",
                    "title": "Plan the supplied feature",
                    "kind": "planner",
                }
            ],
        }
    )


def _durable_initial_events(
    *,
    feature_spec_path: str | None = "docs/spec.md",
    extra_run_config: dict[str, Any] | None = None,
    task_units: bool = False,
) -> list[Any]:
    assignments = {
        role: {
            "runner_type": "codex_server",
            "model": "selected-model",
            "profile": profile,
        }
        for role, profile in {
            "planner": "architect",
            "discovery_worker": "summarizer",
            "implementation_worker": "coder",
            "correction_worker": "coder",
            "verifier": "coder",
            "successor_planner": "architect",
        }.items()
    }
    compiled = compile_routine(
        _decision_routine(),
        FakeClock(),
        SequentialIdGenerator(),
        run_id="initial-decision",
        task_units=task_units,
        run_config={
            "feature_spec_path": feature_spec_path,
            "feature_spec_content": "Implement the bounded parser feature.",
            "acceptance_command": "uv run pytest tests/unit/test_parser.py",
            "hidden_oracle_command": "",
            "reliable_plan_skeleton_id": "reliable-plan-fff4f6b7-v1",
            "reliable_plan_selected_runner_type": "codex_server",
            "reliable_plan_model_assignments": {
                "arm_id": "initial-decision-test",
                **assignments,
            },
            "reliable_plan_one_horizon_authorized": True,
            "reliable_plan_remaining_horizons": 1,
            **(extra_run_config or {}),
        },
    )
    durable: list[Any] = []
    for position, item in enumerate(compiled, start=1):
        payload = dict(item.payload)
        if item.event_type == "output_record_accepted":
            payload["graph_position"] = position
        if item.event_type == "input_bound":
            record_ids = cast(list[str], payload["record_ids"])
            payload["bound_at_position"] = position
            payload["record_bound_positions"] = {record_id: position for record_id in record_ids}
        durable.append(item.model_copy(update={"position": position, "payload": payload}))
    return durable


def _initial_context(
    *,
    feature_spec_path: str | None = "docs/spec.md",
    extra_run_config: dict[str, Any] | None = None,
) -> GraphDispatchContext:
    events = _durable_initial_events(
        feature_spec_path=feature_spec_path, extra_run_config=extra_run_config
    )
    projection = build_projection(events)
    node_id = "planner-plan"
    node = node_payload_view(projection, node_id)
    assert node is not None
    return GraphDispatchContext(
        run_id="initial-decision",
        node_id=node_id,
        node_kind="planner",
        node_payload=node,
        requirements=requirements_for_node_view(projection, node_id),
        worktree_path="/tmp/decision-worktree",
        lease_id="lease-initial",
        lease_generation=1,
        execution_id="execution-initial",
        base_snapshot_id="snapshot-initial",
        dispatch_event_id="dispatch-initial",
        graph_projection=projection,
        graph_events=events,
    )


def _discovery_context(*, extra_run_config: dict[str, Any] | None = None) -> GraphDispatchContext:
    """A context of its own over one graph per run config; projections never change in place."""
    built = _built_discovery_context(json.dumps(extra_run_config))
    return replace(
        built, node_payload=deepcopy(built.node_payload), graph_events=list(built.graph_events)
    )


@cache
def _built_discovery_context(extra_run_config: str) -> GraphDispatchContext:
    initial = _initial_context(extra_run_config=json.loads(extra_run_config))
    compilation = compile_discovery_brief(
        initial.graph_projection,
        node_id=initial.node_id,
        decision_request_id="initial-request",
        base_graph_position=initial.graph_position,
        answer={
            "questions": ["Which existing parser seam should own the feature?"],
            "rationale": "Repository ownership still requires judgment.",
            "paths_to_inspect": ["docs/spec.md"],
        },
    )
    patch_events = apply_command(
        initial.graph_projection,
        [],
        "submit_patch",
        {
            "patch_id": compilation.patch_id,
            "base_graph_position": compilation.base_graph_position,
            "ops": list(compilation.ops),
        },
        PatchCommandContext(
            run_id=initial.run_id,
            current_graph_position=initial.graph_position,
            proposed_by_node_id=initial.node_id,
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert patch_events and patch_events[0].event_type == "graph_patch_accepted"
    projection = initial.graph_projection
    durable_patch_events: list[Any] = []
    for offset, event in enumerate(patch_events, start=1):
        position = initial.graph_position + offset
        payload = dict(event.payload)
        if event.event_type == "output_record_accepted":
            payload["graph_position"] = position
        if event.event_type == "input_bound":
            record_ids = cast(list[str], payload["record_ids"])
            payload["bound_at_position"] = position
            payload["record_bound_positions"] = {record_id: position for record_id in record_ids}
        durable = event.model_copy(update={"position": position, "payload": payload})
        projection = reduce_event(projection, durable, enforce_relationships=True)
        durable_patch_events.append(durable)
    discovery_id = next(
        node_id
        for node_id in node_kinds_view(projection)
        if (node := node_payload_view(projection, node_id)) is not None
        and node.get("semantic_stage") == "discovery"
    )
    discovery = node_payload_view(projection, discovery_id)
    assert discovery is not None
    return GraphDispatchContext(
        run_id=initial.run_id,
        node_id=discovery_id,
        node_kind="worker",
        node_payload=discovery,
        requirements=requirements_for_node_view(projection, discovery_id),
        worktree_path="/tmp/decision-worktree",
        lease_id="lease-discovery",
        lease_generation=1,
        execution_id="execution-discovery",
        base_snapshot_id="snapshot-discovery",
        dispatch_event_id="dispatch-discovery",
        graph_projection=projection,
        graph_events=[*initial.graph_events, *durable_patch_events],
    )


def _valid_implementation_plan() -> dict[str, Any]:
    return {
        "summary": "Implement and validate the parser in one bounded batch.",
        "batches": [
            {
                "key": "parser",
                "objective": "Implement the bounded parser feature.",
                "scope": ["src/parser.py", "tests/unit/test_parser.py"],
                "requirements": ["r1"],
                "acceptance": ["The parser behavior satisfies the supplied specification."],
                "checks": [
                    {
                        "name": "parser unit tests",
                        "command_definition": {
                            "argv": ["uv", "run", "pytest", "tests/unit/test_parser.py"]
                        },
                    }
                ],
            }
        ],
    }


def _make_plan_cyclic(plan: dict[str, Any]) -> None:
    first = cast(dict[str, Any], plan["batches"][0])
    first["depends_on"] = ["tests"]
    plan["batches"].append(
        {
            **first,
            "key": "tests",
            "objective": "Add the bounded parser regression tests.",
            "depends_on": ["parser"],
        }
    )


def test_initial_planner_binds_the_controller_owned_requirement() -> None:
    context = _initial_context()

    assert context.requirements == [
        "dynamic_feature_acceptance: Feature specification at docs/spec.md must be "
        "satisfied. Acceptance command: uv run pytest tests/unit/test_parser.py"
    ]
    assert set(context.graph_projection.topology.input_bindings[context.node_id]) == {
        "routine_snapshot",
        "requirement_1",
    }


def test_initial_planner_uses_canonical_discovery_brief_packet_even_when_inputs_are_full() -> None:
    context = _initial_context()
    contract = _submission_contract(context)

    assert contract is not None
    assert contract.interaction_contract == "decision-v1"
    assert len(contract.outputs) == 1
    assert contract.outputs[0].port == "decision"
    expected_schema = DiscoveryBrief.model_json_schema(mode="validation")
    expected_schema["properties"]["paths_to_inspect"]["items"]["enum"] = ["docs/spec.md"]
    assert contract.outputs[0].content_json_schema == expected_schema

    prompt = _prompt_for_node(context)
    assert "What unresolved discovery questions and constraints" in prompt
    assert '"questions"' in prompt
    assert '"rationale"' in prompt
    assert '"paths_to_inspect"' in prompt
    assert "dynamic_feature_acceptance" in prompt
    assert "docs/spec.md" in prompt
    assert "construct_reliable_plan_region" not in prompt
    assert "submit_graph_patch" not in prompt


def test_discovery_uses_canonical_implementation_plan_with_frozen_authority() -> None:
    context = _discovery_context()
    applicability = resolve_decision_applicability(context.graph_projection, context.node_id)
    resolved = resolve_implementation_plan_context(context.graph_projection, context.node_id)
    contract = _submission_contract(context)

    assert applicability is not None
    assert applicability.family == "implementation_plan"
    assert contract is not None
    assert contract.interaction_contract == "decision-v1"
    assert len(contract.outputs) == 1
    assert contract.outputs[0].port == "semantic_artifact"
    assert contract.outputs[0].semantic_schema_id == DECISION_PLAN_SCHEMA_ID
    expected = ImplementationPlan.model_json_schema(mode="validation")
    expected["$defs"]["Batch"]["properties"]["requirements"]["items"]["enum"] = ["r1"]
    assert contract.outputs[0].content_json_schema == expected
    assert dict(resolved.requirement_aliases.object_items()) == {"r1": "dynamic_feature_acceptance"}
    assert [item.port for item in resolved.bound_inputs] == [
        "routine_snapshot",
        "requirement_1",
    ]
    assert resolved.hidden_oracle_available is False


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda plan: plan["batches"][0].update(requirements=["r2"]),
            "unknown requirement aliases",
        ),
        (
            lambda plan: plan["batches"][0].update(depends_on=["missing"]),
            "unknown dependencies",
        ),
        (_make_plan_cyclic, "dependency cycle"),
        (
            lambda plan: plan["batches"][0]["checks"][0].update(
                command_definition=None,
                command_binding="dynamic_feature_hidden_oracle",
            ),
            "unavailable check binding",
        ),
    ],
)
def test_discovery_plan_rejects_unbound_alias_dependency_and_check_choices(
    mutate: Any,
    message: str,
) -> None:
    context = _discovery_context()
    plan = _valid_implementation_plan()
    mutate(plan)

    with pytest.raises((ValidationError, ValueError), match=message):
        resolve_implementation_plan_context(
            context.graph_projection,
            context.node_id,
        ).validate_answer(plan)


def test_discovery_brief_compiles_exact_bound_inputs_into_complete_initial_topology() -> None:
    context = _initial_context()
    resolved = resolve_discovery_brief_context(context.graph_projection, context.node_id)
    answer = {
        "questions": ["Which existing parser seam should own the feature?"],
        "rationale": "Repository ownership still requires judgment.",
        "paths_to_inspect": ["docs/spec.md"],
    }

    first = compile_discovery_brief(
        context.graph_projection,
        node_id=context.node_id,
        decision_request_id="initial-request",
        base_graph_position=context.graph_position,
        answer=answer,
    )
    second = compile_discovery_brief(
        build_projection(context.graph_events),
        node_id=context.node_id,
        decision_request_id="initial-request",
        base_graph_position=context.graph_position,
        answer=answer,
    )

    assert first == second
    assert resolved.scope_choices == ("docs/spec.md",)
    assert dict(resolved.requirement_aliases.object_items()) == {"r1": "dynamic_feature_acceptance"}
    assert [item.port for item in resolved.bound_inputs] == [
        "routine_snapshot",
        "requirement_1",
    ]
    created = [op["node"] for op in first.ops if op["op"] == "create_node"]
    assert [node.get("semantic_stage") for node in created] == [
        "discovery",
        "plan_verification",
        "gap_planning",
    ]
    assert isinstance(created[0]["decision_successor_node_id"], str)
    assert created[0]["access_mode"] == "read_only"
    assert created[0]["scope"] == "docs/spec.md"
    assert created[0]["semantic_schema_id"] == DECISION_PLAN_SCHEMA_ID
    assert "Which existing parser seam" in created[0]["acceptance"][0]
    assert all(
        op["accepted_record_selector"]["record_id"] == "requirement-dynamic-feature-acceptance"
        for op in first.ops
        if op.get("op") == "create_edge" and str(op.get("to_port", "")).startswith("requirement_")
    )
    assert first.decision_record.value.family == "discovery_brief"
    assert first.decision_record.value.bound_input_record_ids == [
        "routine-snapshot-record",
        "requirement-dynamic-feature-acceptance",
    ]
    assert "node_id" not in first.decision_record.value.answer
    assert "requirement_ids" not in first.decision_record.value.answer
    assert "dynamic_feature_acceptance" in first.read_set
    assert "initial" in first.read_set


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            {
                "rationale": "A question was omitted.",
                "paths_to_inspect": ["docs/spec.md"],
            },
            "questions",
        ),
        (
            {
                "questions": ["Same?", "Same?"],
                "rationale": "Duplicate questions are ambiguous.",
            },
            "duplicates",
        ),
        (
            {
                "questions": ["Which seam?"],
                "rationale": "The focus must remain bounded.",
                "paths_to_inspect": ["../outside"],
            },
            "outside supplied paths",
        ),
        (
            {
                "questions": ["Which seam?"],
                "rationale": "Internal identity is controller-owned.",
                "node_id": "planner-picked",
            },
            "extra_forbidden",
        ),
    ],
)
def test_discovery_brief_rejects_missing_duplicate_unknown_and_internal_choices(
    answer: dict[str, Any], message: str
) -> None:
    context = _initial_context()

    with pytest.raises((ValidationError, ValueError), match=message):
        compile_discovery_brief(
            context.graph_projection,
            node_id=context.node_id,
            decision_request_id="invalid-initial-request",
            base_graph_position=context.graph_position,
            answer=answer,
        )
    (apply_command,)


@pytest.mark.graph_qualification
def test_native_plan_worker_can_select_only_the_offered_requirement_catalogue() -> None:
    """A runner derives selectors from its consumed input, never resolver knowledge."""
    context = _discovery_context()
    prompt = _prompt_for_node(context)
    contract_line = next(line for line in prompt.splitlines() if line.startswith("work_contract: "))
    offered = json.loads(contract_line.removeprefix("work_contract: "))
    catalogue = offered.get("requirements")
    assert isinstance(catalogue, list) and catalogue, "native worker omitted requirement catalogue"
    aliases = [row["alias"] for row in catalogue]
    plan = _valid_implementation_plan()
    plan["batches"][0]["requirements"] = aliases
    contract = _submission_contract(context)
    assert contract is not None
    validate_submission_arguments(contract, {"outputs": {"semantic_artifact": plan}})
    compilation = compile_implementation_plan(
        context.graph_projection,
        node_id=context.node_id,
        execution_id="offered-aliases",
        answer=plan,
    )
    assert compilation is not None
    schema = contract.outputs[0].content_json_schema
    assert schema is not None
    assert schema["$defs"]["Batch"]["properties"]["requirements"]["items"]["enum"] == aliases
    for invalid in (["r999"], ["dynamic_feature_acceptance"]):
        plan["batches"][0]["requirements"] = invalid
        with pytest.raises(ValueError, match="not one of|does not match"):
            validate_submission_arguments(contract, {"outputs": {"semantic_artifact": plan}})


@pytest.mark.graph_qualification
async def test_codex_native_turn_consumes_offered_plan_aliases_and_schema() -> None:
    from orchestrator.runners import SubmissionInvocation, SubmissionAcknowledgement
    from tests.unit.test_codex_server_transport import (
        _make_agent,
        _ctx,
        _turn_completed,
        _noop_checklist,
        _FakeStdioTransport,
        _tool_call_request,
    )

    class PromptChoosingTransport(_FakeStdioTransport):
        async def send(self, message: dict[str, Any]) -> None:
            await super().send(message)
            if message.get("method") != "turn/start":
                return
            text = "\n".join(
                item["text"] for item in message["params"]["input"] if item["type"] == "text"
            )
            line = next(line for line in text.splitlines() if line.startswith("work_contract: "))
            offered = json.JSONDecoder().raw_decode(line.removeprefix("work_contract: "))[0]
            aliases = [row["alias"] for row in offered["requirements"]]
            assert aliases
            assert (
                "internal logical IDs are not selectors"
                in offered["requirement_selection_policy"]["selection_rule"]
            )
            thread = next(item for item in self.sent if item.get("method") == "thread/start")
            tool = next(
                tool for tool in thread["params"]["dynamicTools"] if tool["name"] == "submit"
            )
            from jsonschema import Draft202012Validator

            plan = _valid_implementation_plan()
            plan["batches"][0]["requirements"] = aliases
            arguments = {"outputs": {"semantic_artifact": plan}}
            Draft202012Validator(tool["inputSchema"]).validate(arguments)
            invalid = _valid_implementation_plan()
            invalid["batches"][0]["requirements"] = ["r999"]
            self._queue.put_nowait(
                _tool_call_request("submit", {"outputs": {"semantic_artifact": invalid}}, 80)
            )
            self._queue.put_nowait(_tool_call_request("submit", arguments, 81))
            self._queue.put_nowait(_turn_completed())

    graph = _discovery_context()
    agent, transport = _make_agent([], transport_class=PromptChoosingTransport)
    execution = _ctx(node_kind="worker")
    execution.prompt = _prompt_for_node(graph)
    execution.submission_contract = _submission_contract(graph)
    compiled = []

    async def submit(invocation: SubmissionInvocation) -> SubmissionAcknowledgement:
        assert invocation.arguments is not None
        from orchestrator.graph import validate_decision_requirement_aliases

        plan = invocation.arguments["outputs"]["semantic_artifact"]
        validate_decision_requirement_aliases(graph.graph_projection, graph.node_id, plan)
        compiled.append(
            compile_implementation_plan(
                graph.graph_projection,
                node_id=graph.node_id,
                execution_id="native-offered",
                answer=plan,
            )
        )
        return SubmissionAcknowledgement(disposition="durably_staged", message="Plan accepted")

    await agent.execute(context=execution, on_checklist_update=_noop_checklist, on_submit=submit)
    assert len(compiled) == 1
    rejected = next(message for message in transport.sent if message.get("id") == 80)
    diagnostic = str(rejected["result"])
    assert "valid requirement aliases" in diagnostic
    assert "r1" in diagnostic


@pytest.mark.graph_qualification
def test_native_requirement_catalogue_overflow_fails_closed() -> None:
    from dataclasses import replace
    from orchestrator.graph_runtime.errors import InvalidExecutionContractError

    context = _discovery_context()
    events = []
    for event in context.graph_events:
        payload = dict(event.payload)
        if (
            event.event_type == "output_record_accepted"
            and payload.get("schema") == "RequirementRecord"
        ):
            payload["value"] = {**payload["value"], "text": "acceptance " * 5000}
        events.append(event.model_copy(update={"payload": payload}))
    expanded = replace(context, graph_projection=build_projection(events), graph_events=events)
    with pytest.raises(InvalidExecutionContractError, match="section limit"):
        _prompt_for_node(expanded)


@pytest.mark.graph_qualification
def test_native_plan_missing_requirement_record_fails_closed() -> None:
    from dataclasses import replace
    from orchestrator.graph import DecisionContractResolutionError

    context = _discovery_context()
    events = [
        event
        for event in context.graph_events
        if not (
            event.event_type == "output_record_accepted"
            and event.payload.get("schema") == "RequirementRecord"
        )
    ]
    incomplete = replace(context, graph_projection=build_projection(events), graph_events=events)
    with pytest.raises(DecisionContractResolutionError, match="requirement"):
        _prompt_for_node(incomplete)


@pytest.mark.parametrize("count", [2, 4])
@pytest.mark.parametrize("scramble_order", [True, False])
@pytest.mark.graph_qualification
def test_canonical_plan_requirement_catalogue_preserves_explicit_alias_text_order(
    count: int,
    scramble_order: bool,
) -> None:
    from orchestrator.graph import FrozenMap

    original = resolve_implementation_plan_context(
        _discovery_context().graph_projection, _discovery_context().node_id
    )
    aliases = FrozenMap({f"r{index}": f"REQ-{index}" for index in range(1, count + 1)})
    # Deliberately disagree with this process's hash-map traversal order.
    ordered = (
        tuple(reversed(tuple(alias for alias, _ in aliases.object_items())))
        if scramble_order
        else tuple(f"r{index}" for index in range(1, count + 1))
    )
    expected = [{"alias": alias, "text": f"Acceptance for {alias}"} for alias in ordered]
    resolved = original.model_copy(
        update={
            "requirement_aliases": aliases,
            "requirement_alias_order": ordered,
            "requirement_texts": tuple(row["text"] for row in expected),
            "requirement_record_ids": tuple(f"record-{alias}" for alias in ordered),
        }
    )
    assert resolved.protected_question_context()["requirements"] == expected


@pytest.mark.graph_qualification
def test_requirement_selector_boundary_preserves_canonical_null_command_choices() -> None:
    from orchestrator.graph import validate_decision_requirement_aliases

    context = _discovery_context()
    offered = json.loads(
        next(
            line.removeprefix("work_contract: ")
            for line in _prompt_for_node(context).splitlines()
            if line.startswith("work_contract: ")
        )
    )
    aliases = [row["alias"] for row in offered["requirements"]]
    plan = _valid_implementation_plan()
    plan["batches"][0]["requirements"] = aliases
    # Canonical model serialization preserves an unselected command choice as null.
    canonical = ImplementationPlan.model_validate(plan).model_dump(mode="json")
    assert canonical["batches"][0]["checks"][0]["command_binding"] is None
    validate_decision_requirement_aliases(context.graph_projection, context.node_id, canonical)
    for invalid in ("r999", "dynamic_feature_acceptance"):
        canonical["batches"][0]["requirements"] = [invalid]
        with pytest.raises(ValueError, match="valid requirement aliases") as rejected:
            validate_decision_requirement_aliases(
                context.graph_projection, context.node_id, canonical
            )
        assert str(aliases) in str(rejected.value)

    canonical["batches"][0]["requirements"] = aliases
    canonical["batches"][0]["checks"][0]["command_binding"] = "dynamic_feature_hidden_oracle"
    validate_decision_requirement_aliases(context.graph_projection, context.node_id, canonical)
    with pytest.raises(ValidationError, match="exactly one"):
        ImplementationPlan.model_validate(canonical)
