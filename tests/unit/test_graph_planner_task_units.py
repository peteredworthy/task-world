"""Planner patches declare fixed task-unit membership at the command boundary."""

from __future__ import annotations

import json
import re
import sys
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any

import pytest
from hypothesis import settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule

from orchestrator.config import (
    CodingProgram,
    ProgramCommand,
    RoutineConfig,
    RoutineValidationError,
    load_routine_from_path,
)
from orchestrator.graph import (
    EXECUTABLE_NODE_KINDS,
    Actor,
    ActorKind,
    EdgeProjection,
    FakeClock,
    GraphProjection,
    PatchCommandContext,
    SequentialIdGenerator,
    apply_command,
    build_projection,
    compile_routine,
    edges_view,
    file_state_records_view,
    initial_projection,
    input_bindings_for_node_view,
    input_bindings_view,
    leases_view,
    node_kinds_view,
    node_payload_view,
    node_roles_view,
    node_states_view,
    output_record_payloads_view,
    reduce_event,
    task_region_snapshot_authority_view,
    task_states_view,
    task_units_view,
    validate_graph_routine,
)
from orchestrator.graph_runtime import instantiate_horizon_template
from tests.unit.graph_task_unit_harness import (
    CommandResult,
    UnitInvariantOracle,
    UnitRun,
    durable_event,
    rejections,
    started_run,
    _check_record,
    _callback_payload,
    _verification_record,
)
from tests.unit.graph_test_utils import event as graph_event

pytestmark = pytest.mark.graph_qualification


def _submit(run: UnitRun, ops: list[dict[str, Any]], patch_id: str = "planner-patch"):
    return apply_command(
        run.projection,
        run.events,
        "submit_patch",
        {"patch_id": patch_id, "base_graph_position": len(run.events) - 1, "ops": ops},
        PatchCommandContext(
            run_id=run.run_id,
            current_graph_position=len(run.events) - 1,
            proposed_by_node_id="planner-test",
            actor_role="planner",
            actor=Actor(kind=ActorKind.CONTROLLER),
        ),
        run.clock,
        run.ids,
    )


def _horizon_ops() -> list[dict[str, Any]]:
    implementation = instantiate_horizon_template(
        "implementation_region", region_id="region-new", candidate_id="candidate-new"
    )
    validation = instantiate_horizon_template("validation_region", region_id="region-new")
    return [
        *implementation["ops"],
        *validation["ops"],
        {
            "op": "create_node",
            "node": {
                "node_id": "check-region-new",
                "kind": "check",
                "role": "batch_check",
                "state": "planned",
                "task_region_id": "region-new",
                "command_definition": {"argv": ["true"]},
            },
        },
        {
            "op": "create_edge",
            "edge_id": "worker-to-check",
            "from_node_id": "worker-implementation-region-new",
            "from_port": "candidate",
            "to_node_id": "check-region-new",
            "to_port": "candidate_under_test",
            "accepted_record_selector": {
                "record_type": "candidate",
                "schema": "ImplementationCandidate",
            },
        },
    ]


def _accepted(run: UnitRun, ops: list[dict[str, Any]]):
    emitted = _submit(run, ops)
    assert emitted[0].event_type == "graph_patch_accepted", str(emitted[0].payload)
    events = list(run.events)
    projection = run.projection
    for item in emitted:
        item = durable_event(item, len(events))
        projection = reduce_event(projection, item, enforce_relationships=True)
        events.append(item)
    return emitted, events, projection


def _accepted_graph_facts(projection: GraphProjection) -> tuple[Any, ...]:
    """All public accepted-state surfaces must survive a rejected patch unchanged."""
    kinds = node_kinds_view(projection)
    return (
        kinds,
        {node_id: node_payload_view(projection, node_id) for node_id in kinds},
        node_states_view(projection),
        edges_view(projection),
        input_bindings_view(projection),
        output_record_payloads_view(projection),
        file_state_records_view(projection),
        task_units_view(projection),
        task_states_view(projection),
        task_region_snapshot_authority_view(projection),
        leases_view(projection),
    )


def _checked_patch(
    run: UnitRun, ops: list[dict[str, Any]], *, patch_id: str, accepted: bool
) -> list[Any]:
    before = _accepted_graph_facts(run.projection)
    history = tuple(run.events)
    emitted = _submit(run, ops, patch_id)
    assert emitted[0].event_type == (
        "graph_patch_accepted" if accepted else "graph_patch_rejected"
    ), emitted[0].payload
    positioned = []
    for item in emitted:
        item = durable_event(item, len(run.events))
        run.projection = reduce_event(run.projection, item, enforce_relationships=True)
        run.events.append(item)
        positioned.append(item)
    for check in run.after_command:
        check(run, CommandResult("submit_patch", positioned))
    if not accepted:
        assert [event.event_type for event in positioned] == ["graph_patch_rejected"]
        assert _accepted_graph_facts(run.projection) == before
        assert tuple(run.events[: len(history)]) == history
    return positioned


def test_horizon_patch_declares_worker_and_bound_evaluators_atomically_and_replays() -> None:
    run = started_run(steps=1)
    emitted, events, projection = _accepted(run, _horizon_ops())
    declarations = [event for event in emitted if event.event_type == "task_unit_declared"]
    assert len(declarations) == 1
    unit = task_units_view(projection)["region-new"].unit
    assert unit.worker_node_id == "worker-implementation-region-new"
    assert set(unit.evaluator_node_ids) == {"verifier-validation-region-new", "check-region-new"}
    patch_id = emitted[0].payload["patch_id"]
    created = {
        event.payload["node_id"]: event.payload
        for event in emitted
        if event.event_type == "node_created"
    }
    assert set(unit.member_node_ids) <= created.keys()
    assert all(created[node_id]["patch_id"] == patch_id for node_id in unit.member_node_ids)
    candidate_edges = [
        event.payload
        for event in emitted
        if event.event_type == "edge_created"
        and event.payload["from_node_id"] == unit.worker_node_id
        and event.payload["from_port"] == "candidate"
        and event.payload["to_port"] == "candidate_under_test"
    ]
    assert len(candidate_edges) == len(unit.evaluator_node_ids)
    assert {edge["to_node_id"] for edge in candidate_edges} == set(unit.evaluator_node_ids)
    assert all(
        edge["patch_id"] == patch_id
        and edge["required"] is True
        and edge["accepted_record_selector"]
        == {"record_type": "candidate", "schema": "ImplementationCandidate"}
        for edge in candidate_edges
    )
    assert (
        unit.current_candidate_id
        == node_payload_view(projection, unit.worker_node_id)["candidate_id"]
    )
    assert task_units_view(build_projection(events))["region-new"].unit == unit


@pytest.mark.parametrize(("first_verdict", "second_verdict"), [("fail", "pass"), ("pass", "fail")])
def test_two_verifiers_wait_for_both_and_revise_if_either_fails(
    first_verdict: str, second_verdict: str
) -> None:
    """One failing evaluator decides a revision regardless of delivery order."""
    run = started_run(steps=1)
    ops = _horizon_ops()[:3]
    second = deepcopy(ops[1])
    second["node"]["node_id"] = "verifier-validation-second"
    second_edge = deepcopy(ops[2])
    second_edge["edge_id"] = "worker-to-second-verifier"
    second_edge["to_node_id"] = "verifier-validation-second"
    ops.extend([second, second_edge])
    requirement = "requirement-s-01-t-01-req-1"
    for target in (
        "worker-implementation-region-new",
        "verifier-validation-region-new",
        "verifier-validation-second",
    ):
        ops.append(
            {
                "op": "create_edge",
                "edge_id": f"requirement-{target}",
                "from_node_id": requirement,
                "from_port": "requirement",
                "to_node_id": target,
                "to_port": "requirement_1",
            }
        )
    _, run.events, run.projection = _accepted(run, ops)
    unit = run.units()["region-new"].unit
    assert set(unit.evaluator_node_ids) == {
        "verifier-validation-region-new",
        "verifier-validation-second",
    }
    worker = unit.worker_node_id
    first, second_id = "verifier-validation-region-new", "verifier-validation-second"
    for _ in range(10):
        scheduled = run.command(
            "schedule_tick",
            {"max_grants": 10, "lease_seconds": 600, "base_snapshot_id": "baseline"},
        )
        leased = []
        for event in scheduled.events:
            if event.event_type != "lease_granted":
                continue
            node_id = str(event.payload["node_id"])
            run.leases[node_id] = dict(event.payload)
            run.command(
                "acknowledge_start",
                {
                    "node_id": node_id,
                    "lease_id": event.payload["lease_id"],
                    "lease_generation": event.payload["generation"],
                    "execution_id": event.payload["execution_id"],
                },
            )
            leased.append(node_id)
        for node_id in leased:
            if node_id not in {first, second_id}:
                run.deliver(node_id)
        if first in leased and second_id in leased:
            break
    assert first in run.leases and second_id in run.leases, (
        run.states(),
        [(event.event_type, event.payload) for event in run.events[-20:]],
    )
    assert run.states()[worker] == "submitted"

    def deliver_verifier(node_id: str, verdict: str):
        lease = run.leases.pop(node_id)
        record = _verification_record(
            node_id, "region-new", unit.current_candidate_id, "REQ-1", verdict
        )
        return run.command(
            "submit_callback", _callback_payload(node_id, lease, len(run.events) - 1, [record])
        )

    deliver_verifier(first, first_verdict)
    assert run.units()["region-new"].unit.revision == 1
    assert run.units()["region-new"].unit.status == "open"
    assert task_states_view(run.projection)["region-new"] != "accepted"
    assert (
        task_region_snapshot_authority_view(run.projection)["region-new"].accepted_snapshot is None
    )
    result = deliver_verifier(second_id, second_verdict)
    revised = run.units()["region-new"].unit
    assert (revised.status, revised.revision) == ("open", 2)
    assert any(event.event_type == "task_revision_opened" for event in result.events)
    assert not any(event.event_type == "task_unit_closed" for event in result.events)
    assert task_units_view(build_projection(run.events))["region-new"].unit == revised


@pytest.mark.parametrize("node_index", [0, 1, 3], ids=["worker", "verifier", "check"])
@pytest.mark.parametrize("state", ["ready", "running", "submitted", "completed", "failed"])
def test_new_unit_members_must_begin_planned_without_changing_the_graph(
    node_index: int, state: str
) -> None:
    run = started_run(steps=1)
    before = run.projection
    ops = _horizon_ops()
    ops[node_index]["node"]["state"] = state
    result = _submit(run, ops, f"unsafe-initial-{node_index}-{state}")
    assert [event.event_type for event in result] == ["graph_patch_rejected"]
    after = reduce_event(before, durable_event(result[0], len(run.events)))
    assert after.nodes == before.nodes
    assert after.topology == before.topology
    assert task_units_view(after) == task_units_view(before)


def test_candidate_evaluator_with_wrong_exact_record_is_rejected() -> None:
    run = started_run(steps=1)
    ops = _horizon_ops()
    ops[2]["accepted_record_selector"]["record_id"] = "some-other-candidate"
    result = _submit(run, ops, "wrong-candidate")
    assert result[0].event_type == "graph_patch_rejected", result[0].payload


def test_candidate_selector_for_first_attempt_is_not_pinned_to_that_attempt() -> None:
    run = started_run(steps=1)
    ops = _horizon_ops()
    ops[2]["accepted_record_selector"]["record_id"] = "candidate-new"
    emitted, _, _ = _accepted(run, ops)
    edge = next(
        item
        for item in emitted
        if item.event_type == "edge_created"
        and item.payload["edge_id"] == "edge-implementation-validation-region-new"
    )
    assert "record_id" not in edge.payload["accepted_record_selector"]


@pytest.mark.parametrize("edge_index", [2, 4], ids=["verifier", "check"])
@pytest.mark.parametrize("invalid", ["optional", "state_dependency", "candidate_alias"])
def test_unit_evaluator_requires_a_bound_current_candidate(edge_index: int, invalid: str) -> None:
    run = started_run(steps=1)
    ops = _horizon_ops()
    edge = ops[edge_index]
    if invalid == "optional":
        edge["required"] = False
    elif invalid == "state_dependency":
        edge["dependency_type"] = "state_dependency"
    else:
        edge["to_port"] = "candidate"
    _checked_patch(run, ops, patch_id=f"reject-{invalid}-{edge_index}", accepted=False)
    assert build_projection(run.events) == run.projection


@pytest.mark.parametrize("edge_index", [2, 4], ids=["verifier", "check"])
def test_optional_duplicate_candidate_edge_cannot_weaken_a_unit(edge_index: int) -> None:
    run = started_run(steps=1)
    ops = _horizon_ops()
    duplicate = deepcopy(ops[edge_index])
    duplicate["edge_id"] += "-optional"
    duplicate["required"] = False
    ops.append(duplicate)
    result = _submit(run, ops, f"duplicate-{edge_index}")
    assert [event.event_type for event in result] == ["graph_patch_rejected"]


@pytest.mark.parametrize("existing_unit", [False, True], ids=["new-unit", "existing-unit"])
@pytest.mark.parametrize("source_kind", ["concrete", "wildcard"])
def test_required_state_dependency_between_unit_members_is_rejected_atomically(
    existing_unit: bool, source_kind: str
) -> None:
    run = started_run(steps=1)
    if existing_unit:
        _, run.events, run.projection = _accepted(run, _horizon_ops())
    before = run.projection
    ops = [] if existing_unit else _horizon_ops()
    edge = {
        "op": "create_edge",
        "edge_id": "unit-evaluator-state-dependency",
        "from_node_id": "check-region-new",
        "from_port": "check_result",
        "to_node_id": "verifier-validation-region-new",
        "to_port": "check_result",
        "dependency_type": "state_dependency",
        "required": True,
    }
    if source_kind == "wildcard":
        edge.update(from_node_id="*", from_node_kind="check", from_node_role="batch_check")
    ops.append(edge)
    result = _submit(run, ops, f"state-dependency-{existing_unit}")
    assert [event.event_type for event in result] == ["graph_patch_rejected"]
    after = reduce_event(before, durable_event(result[0], len(run.events)))
    assert after.nodes == before.nodes
    assert after.topology == before.topology
    assert task_units_view(after) == task_units_view(before)


@pytest.mark.parametrize("existing_unit", [False, True], ids=["new-unit", "existing-unit"])
def test_optional_state_dependency_does_not_block_unit_members(existing_unit: bool) -> None:
    run = started_run(steps=1)
    if existing_unit:
        _, run.events, run.projection = _accepted(run, _horizon_ops())
    ops = [] if existing_unit else _horizon_ops()
    ops.append(
        {
            "op": "create_edge",
            "edge_id": "optional-unit-state-dependency",
            "from_node_id": "check-region-new",
            "from_port": "check_result",
            "to_node_id": "verifier-validation-region-new",
            "to_port": "check_result",
            "dependency_type": "state_dependency",
            "required": False,
        }
    )
    emitted, _, _ = _accepted(run, ops)
    assert emitted[0].event_type == "graph_patch_accepted"


@pytest.mark.parametrize("dependency_type", ["input_binding", "state_dependency"])
def test_existing_unit_evaluator_cannot_acquire_another_candidate_edge(
    dependency_type: str,
) -> None:
    run = started_run(steps=1)
    before = run.projection
    result = _submit(
        run,
        [
            {
                "op": "create_edge",
                "edge_id": f"late-candidate-{dependency_type}",
                "from_node_id": "worker-s-01-t-01",
                "from_port": "candidate",
                "to_node_id": "verifier-s-01-t-01",
                "to_port": "candidate_under_test",
                "dependency_type": dependency_type,
                "required": True,
            }
        ],
        f"late-candidate-{dependency_type}",
    )
    assert [event.event_type for event in result] == ["graph_patch_rejected"]
    after = reduce_event(before, durable_event(result[0], len(run.events)))
    assert after.nodes == before.nodes
    assert after.topology == before.topology
    assert task_units_view(after) == task_units_view(before)


def test_legacy_patch_allows_intra_region_state_dependency() -> None:
    run = started_run(steps=1, task_units=False)
    ops = _horizon_ops()
    ops.append(
        {
            "op": "create_edge",
            "edge_id": "legacy-evaluator-state-dependency",
            "from_node_id": "check-region-new",
            "from_port": "check_result",
            "to_node_id": "verifier-validation-region-new",
            "to_port": "check_result",
            "dependency_type": "state_dependency",
            "required": True,
        }
    )
    emitted, _, projection = _accepted(run, ops)
    assert not any(event.event_type == "task_unit_declared" for event in emitted)
    assert not task_units_view(projection)


@pytest.mark.parametrize("existing_unit", [False, True], ids=["new-unit", "existing-unit"])
def test_unit_evaluator_cannot_bind_a_foreign_candidate(existing_unit: bool) -> None:
    run = started_run(steps=1)
    discovery = instantiate_horizon_template("discovery_region", region_id="foreign")
    _, run.events, run.projection = _accepted(run, discovery["ops"])
    before = run.projection
    ops = [] if existing_unit else _horizon_ops()
    ops.append(
        {
            "op": "create_edge",
            "edge_id": "foreign-candidate",
            "from_node_id": "worker-discovery-foreign",
            "from_port": "candidate",
            "to_node_id": (
                "verifier-s-01-t-01" if existing_unit else "verifier-validation-region-new"
            ),
            "to_port": "candidate_under_test",
        }
    )
    result = _submit(run, ops, "foreign-candidate")
    assert [event.event_type for event in result] == ["graph_patch_rejected"]
    after = reduce_event(before, durable_event(result[0], len(run.events)))
    assert after.nodes == before.nodes
    assert after.topology == before.topology
    assert task_units_view(after) == task_units_view(before)


def test_planner_patch_stays_legacy_when_unit_mode_is_disabled() -> None:
    run = started_run(steps=1, task_units=False)
    emitted, _, projection = _accepted(run, _horizon_ops())
    assert not any(item.event_type == "task_unit_declared" for item in emitted)
    assert not task_units_view(projection)
    assert (
        node_payload_view(projection, "worker-implementation-region-new")["candidate_id"]
        == "candidate-new"
    )


@pytest.mark.parametrize("edge_change", ["optional", "state_dependency", "candidate_alias"])
def test_legacy_candidate_edges_keep_their_existing_admission(edge_change: str) -> None:
    run = started_run(steps=1, task_units=False)
    ops = _horizon_ops()
    if edge_change == "optional":
        ops[2]["required"] = False
    elif edge_change == "state_dependency":
        ops[2]["dependency_type"] = "state_dependency"
    else:
        ops[2]["to_port"] = "candidate"
    emitted, _, projection = _accepted(run, ops)
    assert not any(event.event_type == "task_unit_declared" for event in emitted)
    assert not task_units_view(projection)


@pytest.mark.parametrize(
    ("had_unit", "mode", "expected"),
    [(True, None, True), (True, False, False), (False, None, False)],
)
def test_historical_mode_replay_uses_existing_units_only_if_mode_is_missing(
    had_unit: bool, mode: bool | None, expected: bool
) -> None:
    run = started_run(steps=1, task_units=had_unit)
    rewritten = []
    for item in run.events:
        if (
            item.event_type == "output_record_accepted"
            and item.payload.get("record_id") == "routine-snapshot-record"
        ):
            value = dict(item.payload["value"])
            if mode is None:
                value.pop("task_units", None)
            else:
                value["task_units"] = mode
            item = item.model_copy(update={"payload": {**item.payload, "value": value}})
        rewritten.append(item)
    run.events = rewritten
    run.projection = build_projection(rewritten)
    emitted, _, _ = _accepted(run, _horizon_ops())
    assert any(event.event_type == "task_unit_declared" for event in emitted) is expected


def test_corrective_template_starts_its_new_unit_with_a_fresh_crash_attempt() -> None:
    run = started_run(steps=1)
    gap = durable_event(
        graph_event(
            "node_created",
            {
                "node_id": "planner-gap-region-fix",
                "kind": "planner",
                "role": "gap_planner",
                "state": "completed",
            },
        ),
        len(run.events),
    )
    run.projection = reduce_event(run.projection, gap, enforce_relationships=True)
    run.events.append(gap)
    template = instantiate_horizon_template("corrective_work_region", region_id="region-fix")
    assert template["ops"][0]["node"]["attempt_number"] == 2
    _, _, projection = _accepted(run, template["ops"])
    facts = task_units_view(projection)["region-fix"]
    assert facts.unit.revision == 1
    assert facts.worker_attempt_number == 1
    for node_id in facts.unit.member_node_ids:
        assert node_payload_view(projection, node_id)["attempt_number"] == 1


def test_final_invariant_is_run_scoped_even_when_template_uses_worker_region() -> None:
    run = started_run(steps=1)
    final = instantiate_horizon_template("final_invariant_region", region_id="region-new")
    final["ops"][0]["task_region_id"] = "region-new"
    final["ops"][0]["step_id"] = "S-01"
    final["ops"][0]["task_id"] = "T-01"
    final["ops"][0]["node"]["command_definition"] = {"argv": ["true"]}
    emitted, _, projection = _accepted(run, [*_horizon_ops(), *final["ops"]])
    unit = task_units_view(projection)["region-new"].unit
    final_node = node_payload_view(projection, "check-final-invariant-region-new")
    assert final_node is not None
    assert final_node.get("task_region_id") is None
    assert "check-final-invariant-region-new" not in unit.evaluator_node_ids
    assert any(item.event_type == "task_unit_declared" for item in emitted)


@cache
def _unit_closed_before_final(
    source_kind: str,
) -> tuple[UnitRun, dict[str, Any], dict[str, Any]]:
    """Close a revised unit whose workflow final invariant has not run yet."""
    run = started_run(steps=1)
    original_requirement = "requirement-s-01-t-01-req-1"
    new_requirement = "requirement-implementation-region-new-req-1"
    for source in list(run.events):
        if (
            source.event_type == "node_created"
            and source.payload.get("node_id") == original_requirement
        ):
            item = source.model_copy(
                update={"payload": {**source.payload, "node_id": new_requirement}}
            )
        elif (
            source.event_type == "output_record_accepted"
            and source.payload.get("record_id") == original_requirement
        ):
            item = source.model_copy(
                update={
                    "payload": {
                        **source.payload,
                        "record_id": new_requirement,
                        "producer_node_id": new_requirement,
                    }
                }
            )
        else:
            continue
        item = durable_event(item, len(run.events))
        run.projection = reduce_event(run.projection, item, enforce_relationships=True)
        run.events.append(item)
    ops = _horizon_ops()
    for op in ops:
        if op.get("op") == "create_node" and op["node"].get("kind") in {"verifier", "check"}:
            op["node"]["base_snapshot_selection"] = "candidate_under_test"
    for node_id in (
        "worker-implementation-region-new",
        "verifier-validation-region-new",
        "check-region-new",
    ):
        if node_id == "worker-implementation-region-new":
            ops.append(
                {
                    "op": "create_edge",
                    "edge_id": f"snapshot-{node_id}",
                    "from_node_id": "routine-snapshot",
                    "from_port": "snapshot",
                    "to_node_id": node_id,
                    "to_port": "routine_snapshot",
                }
            )
        if node_id != "check-region-new":
            ops.append(
                {
                    "op": "create_edge",
                    "edge_id": f"requirement-{node_id}",
                    "from_node_id": new_requirement,
                    "from_port": "requirement",
                    "to_node_id": node_id,
                    "to_port": "requirement_1",
                }
            )
    final = instantiate_horizon_template("final_invariant_region", region_id="region-new")
    final["ops"][0]["node"]["command_definition"] = {"argv": ["true"]}
    final["ops"][0]["node"]["base_snapshot_selection"] = "latest_accepted"
    final["ops"][1]["accepted_record_selector"]["record_id"] = (
        "verification-verifier-validation-region-new-candidate-new-2"
    )
    final["ops"].append(
        {
            "op": "create_edge",
            "edge_id": "verifier-before-final",
            "from_node_id": "verifier-validation-region-new",
            "from_port": "verification_report",
            "to_node_id": "check-final-invariant-region-new",
            "to_port": "verification_evidence",
            "dependency_type": "state_dependency",
            "required": True,
        }
    )
    gap = instantiate_horizon_template("gap_analysis_region", region_id="region-new")
    gap["ops"][0]["node"]["base_snapshot_selection"] = "latest_accepted"
    if source_kind == "wildcard":
        edge = gap["ops"][1]
        edge["from_node_id"] = "*"
        edge["from_node_kind"] = "verifier"
        edge["from_node_role"] = "verifier"
    final_failure_edge = {
        "op": "create_edge",
        "edge_id": "final-to-gap",
        "from_node_id": "check-final-invariant-region-new",
        "from_port": "check_result",
        "to_node_id": "planner-gap-region-new",
        "to_port": "verification_evidence",
        "required": False,
        "accepted_record_selector": {
            "record_type": "check_result",
            "schema": "CheckResult",
            "status": "failed",
        },
    }
    if source_kind == "mixed":
        gap["ops"].append(final_failure_edge)
    initial_gap = deepcopy(gap["ops"])
    if source_kind == "backfill":
        initial_gap[1]["edge_id"] = "initial-gap-edge"
        initial_gap[1]["accepted_record_selector"]["record_id"] = "unrelated-report"
    _, run.events, run.projection = _accepted(run, [*ops, *final["ops"], *initial_gap])

    # Drive the scheduled work through the same kernel callbacks used for
    # compiled units; the final invariant has not itself run or passed.
    failed = False
    first_candidate = None
    first_snapshot = None
    late_edge: dict[str, Any] = {}
    first_failure_node = (
        "check-region-new" if source_kind == "unit_check" else "verifier-validation-region-new"
    )
    for _ in range(12):
        leased = run.tick()
        for node_id in sorted(leased, key=lambda node: node != first_failure_node):
            if node_id == "check-final-invariant-region-new":
                raise AssertionError("final invariant ran before the unit closed")
            if node_id == "worker-implementation-region-new" and failed:
                assert run.leases[node_id]["base_snapshot_id"] == first_snapshot
            if node_id == first_failure_node and not failed:
                first_candidate = run.units()["region-new"].unit.current_candidate_id
                first_snapshot = run.units()["region-new"].current_candidate_snapshot_id
                delivered = run.deliver(node_id, verdict="fail")
                if source_kind == "unit_check":
                    assert any(
                        event.event_type == "output_record_accepted"
                        and event.payload.get("record_type") == "check_result"
                        and event.payload["value"]["status"] == "failed"
                        for event in delivered.events
                    )
                else:
                    assert any(
                        event.event_type == "verification_failed" for event in delivered.events
                    )
                assert run.units()["region-new"].unit.revision == 1
                sibling = (
                    "verifier-validation-region-new"
                    if source_kind == "unit_check"
                    else "check-region-new"
                )
                assert run.states()[sibling] == "running"
                if source_kind == "backfill":
                    late_edge = deepcopy(gap["ops"][1])
                    late_edge["from_node_id"] = "*"
                    late_edge["from_node_kind"] = "verifier"
                    late_edge["from_node_role"] = "verifier"
                    before = run.projection
                    emitted = _submit(run, [late_edge], "late-gap")
                    assert [event.event_type for event in emitted] == ["graph_patch_rejected"]
                    after = reduce_event(before, durable_event(emitted[0], len(run.events)))
                    assert after.nodes == before.nodes
                    assert after.topology == before.topology
                    assert task_units_view(after) == task_units_view(before)
                if source_kind in {"late_mixed", "late_live"}:
                    assert run.states()["planner-gap-region-new"] == "retired"
                    late_ops = [final_failure_edge]
                    if source_kind == "late_live":
                        late_ops.extend(
                            [
                                {
                                    "op": "create_node",
                                    "node": {
                                        "node_id": "planner-gap-live",
                                        "kind": "planner",
                                        "role": "gap_planner",
                                        "state": "planned",
                                        "task_region_id": "region-live",
                                        "base_snapshot_selection": "latest_accepted",
                                    },
                                },
                                {
                                    "op": "create_edge",
                                    "edge_id": "live-final-to-gap",
                                    "from_node_id": "*",
                                    "from_node_kind": "check",
                                    "from_node_role": "invariant_gate",
                                    "from_port": "check_result",
                                    "to_node_id": "planner-gap-live",
                                    "to_port": "verification_evidence",
                                    "required": True,
                                    "accepted_record_selector": {
                                        "record_type": "check_result",
                                        "schema": "CheckResult",
                                        "status": "failed",
                                    },
                                },
                            ]
                        )
                    emitted = _submit(run, late_ops, "late-final-edge")
                    assert emitted[0].event_type == "graph_patch_accepted", str(emitted[0].payload)
                    for event in emitted:
                        event = durable_event(event, len(run.events))
                        run.projection = reduce_event(
                            run.projection, event, enforce_relationships=True
                        )
                        run.events.append(event)
                run.tick()
                assert run.states()["planner-gap-region-new"] == (
                    "retired"
                    if source_kind
                    in {
                        "unit",
                        "unit_check",
                        "backfill",
                        "late_mixed",
                        "late_live",
                        "late_final",
                        "nonunit_backfill",
                    }
                    else "planned"
                )
                failed = True
            else:
                run.deliver(node_id)
        if run.units()["region-new"].unit.status == "closed":
            break
    unit = run.units()["region-new"].unit
    assert failed and unit.revision == 2
    assert unit.current_candidate_id != first_candidate
    assert task_units_view(build_projection(run.events))["region-new"].unit == unit
    assert unit.status == "closed"
    assert run.states()["planner-gap-region-new"] == (
        "retired"
        if source_kind
        in {
            "unit",
            "unit_check",
            "backfill",
            "late_mixed",
            "late_live",
            "late_final",
            "nonunit_backfill",
        }
        else "planned"
    )
    assert run.units()["region-new"].task_state == "accepted"
    assert run.states()["check-final-invariant-region-new"] != "completed"
    return run, late_edge, final_failure_edge


@pytest.mark.parametrize(
    ("source_kind", "final_outcome"),
    [
        # The first three never run the final check. Only a pass retires a wildcard gap.
        ("unit", "pass"),
        ("unit_check", "pass"),
        ("backfill", "pass"),
        ("wildcard", "pass"),
        *(
            (kind, outcome)
            for kind in ("mixed", "late_mixed", "late_live", "late_final", "nonunit_backfill")
            for outcome in ("fail", "pass")
        ),
    ],
)
def test_task_unit_closes_while_workflow_final_invariant_is_pending(
    source_kind: str, final_outcome: str
) -> None:
    closed, late_edge, final_failure_edge = _unit_closed_before_final(source_kind)
    run = closed.fork()
    unit = run.units()["region-new"].unit
    if source_kind == "backfill":
        emitted = _submit(run, [late_edge], "late-gap-after-unit-closed")
        assert emitted[0].event_type == "graph_patch_accepted", str(emitted[0].payload)
        for event in emitted:
            event = durable_event(event, len(run.events))
            run.projection = reduce_event(run.projection, event, enforce_relationships=True)
            run.events.append(event)
        assert not input_bindings_for_node_view(run.projection, "planner-gap-region-new")
    if source_kind == "late_final":
        edge = deepcopy(final_failure_edge)
        edge["accepted_record_selector"].pop("status")
        emitted = _submit(run, [edge], "late-final-after-unit-closed")
        assert emitted[0].event_type == "graph_patch_accepted", str(emitted[0].payload)
        for event in emitted:
            event = durable_event(event, len(run.events))
            run.projection = reduce_event(run.projection, event, enforce_relationships=True)
            run.events.append(event)
    if source_kind not in {"unit", "unit_check", "backfill"}:
        final_node = "check-final-invariant-region-new"
        run.tick()
        assert final_node in run.leases
        lease = run.leases.pop(final_node)
        record = _check_record(
            final_node, "region-new", unit.current_candidate_id, unit.revision, lease, final_outcome
        )
        result = run.command(
            "submit_callback", _callback_payload(final_node, lease, len(run.events) - 1, [record])
        )
        assert any(event.event_type == "callback_accepted" for event in result.events), (
            result.events
        )
        if source_kind == "nonunit_backfill":
            ops = [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "planner-gap-late-backfill",
                        "kind": "planner",
                        "role": "gap_planner",
                        "state": "planned",
                        "task_region_id": "region-backfill",
                        "base_snapshot_selection": "latest_accepted",
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": "late-final-wildcard",
                    "from_node_id": "*",
                    "from_node_kind": "check",
                    "from_node_role": "invariant_gate",
                    "from_port": "check_result",
                    "to_node_id": "planner-gap-late-backfill",
                    "to_port": "verification_evidence",
                    "required": True,
                    "accepted_record_selector": {
                        "record_type": "check_result",
                        "schema": "CheckResult",
                        "status": "failed",
                    },
                },
            ]
            emitted = _submit(run, ops, "late-nonunit-backfill")
            assert emitted[0].event_type == "graph_patch_accepted", str(emitted[0].payload)
            for event in emitted:
                event = durable_event(event, len(run.events))
                run.projection = reduce_event(run.projection, event, enforce_relationships=True)
                run.events.append(event)
            bindings = input_bindings_for_node_view(run.projection, "planner-gap-late-backfill")
            if final_outcome == "fail":
                assert bindings["verification_evidence"].record_ids == [record["record_id"]]
                assert "planner-gap-late-backfill" in run.tick()
                replayed = build_projection(run.events)
                assert (
                    input_bindings_for_node_view(replayed, "planner-gap-late-backfill") == bindings
                )
                assert node_states_view(replayed)["planner-gap-late-backfill"] == "running"
            else:
                assert not bindings
                run.command("reconcile", {})
                assert run.states()["planner-gap-late-backfill"] == "retired"
            return
        if source_kind == "wildcard":
            run.command("reconcile", {})
            assert run.states()["planner-gap-region-new"] == "retired"
            assert node_states_view(build_projection(run.events))["planner-gap-region-new"] == (
                "retired"
            )
            return
        if source_kind in {"late_mixed", "late_live", "late_final"}:
            run.command("reconcile", {})
            if final_outcome == "fail":
                recovered = [
                    node_id
                    for _ in range(4)
                    for node_id in run.tick()
                    if node_id.startswith("planner-recover-") or node_id == "planner-gap-live"
                ]
                assert recovered, "final-check failure must lease a replacement gap planner"
                if source_kind == "late_live":
                    assert recovered == ["planner-gap-live"]
                    assert not any(node.startswith("planner-recover-") for node in run.states())
                replayed = build_projection(run.events)
                assert node_states_view(replayed)[recovered[0]] == "running"
                assert task_units_view(replayed)["region-new"].unit == unit
            return
        assert run.states()["planner-gap-region-new"] == (
            "retired" if final_outcome == "pass" else "planned"
        ), (
            run.states()["planner-gap-region-new"],
            [(e.event_type, e.payload) for e in result.events],
        )
        run.command("reconcile", {})
        if final_outcome == "pass":
            assert run.states()["planner-gap-region-new"] == "retired"
            assert (
                node_states_view(build_projection(run.events))["planner-gap-region-new"]
                == "retired"
            )
            return
        assert any("planner-gap-region-new" in run.tick() for _ in range(4))
        replayed = build_projection(run.events)
        assert node_states_view(replayed)["planner-gap-region-new"] == "running"
        assert input_bindings_for_node_view(replayed, "planner-gap-region-new") == (
            input_bindings_for_node_view(run.projection, "planner-gap-region-new")
        )
        assert task_units_view(replayed)["region-new"].unit == unit


@pytest.mark.parametrize("gap_case", ["late_wildcard", "mixed_any", "mixed_unrestricted"])
def test_failed_final_audit_after_unit_pass_leases_correction_and_replays(gap_case: str) -> None:
    run = started_run(steps=1)
    old_requirement = "requirement-s-01-t-01-req-1"
    requirement = "requirement-implementation-region-new-req-1"
    for source in list(run.events):
        if source.event_type == "node_created" and source.payload.get("node_id") == old_requirement:
            payload = {**source.payload, "node_id": requirement}
        elif (
            source.event_type == "output_record_accepted"
            and source.payload.get("record_id") == old_requirement
        ):
            payload = {**source.payload, "record_id": requirement, "producer_node_id": requirement}
        else:
            continue
        event = durable_event(source.model_copy(update={"payload": payload}), len(run.events))
        run.projection = reduce_event(run.projection, event, enforce_relationships=True)
        run.events.append(event)

    ops = _horizon_ops()
    for op in ops:
        if op.get("op") == "create_node" and op["node"].get("kind") in {"verifier", "check"}:
            op["node"]["base_snapshot_selection"] = "candidate_under_test"
    for target in ("worker-implementation-region-new", "verifier-validation-region-new"):
        ops.append(
            {
                "op": "create_edge",
                "edge_id": f"requirement-{target}",
                "from_node_id": requirement,
                "from_port": "requirement",
                "to_node_id": target,
                "to_port": "requirement_1",
            }
        )
    ops.append(
        {
            "op": "create_edge",
            "edge_id": "snapshot-worker",
            "from_node_id": "routine-snapshot",
            "from_port": "snapshot",
            "to_node_id": "worker-implementation-region-new",
            "to_port": "routine_snapshot",
        }
    )
    final = instantiate_horizon_template("final_invariant_region", region_id="region-new")
    final["ops"][0]["node"].update(
        command_definition={"argv": ["true"]}, base_snapshot_selection="latest_accepted"
    )
    final["ops"][1]["accepted_record_selector"]["record_id"] = (
        "verification-verifier-validation-region-new-candidate-new-2"
    )
    final["ops"].append(
        {
            "op": "create_edge",
            "edge_id": "unit-before-final",
            "from_node_id": "verifier-validation-region-new",
            "from_port": "verification_report",
            "to_node_id": "check-final-invariant-region-new",
            "to_port": "verification_evidence",
            "dependency_type": "state_dependency",
            "required": True,
        }
    )
    audit = instantiate_horizon_template("validation_region", region_id="region-new")
    audit_id = "verifier-final-audit"
    audit["ops"][0]["node"].update(
        node_id=audit_id,
        semantic_stage="final_audit",
        base_snapshot_selection="latest_accepted",
        inputs=[
            {"port": "requirement_1", "direction": "input", "schema": "RequirementRecord"},
            {
                "port": "dynamic_feature_acceptance",
                "direction": "input",
                "schema": "CheckResult",
            },
            {
                "port": "verification_report_batch_1",
                "direction": "input",
                "schema": "VerificationReport",
            },
        ],
    )
    audit["ops"][1].update(
        edge_id="audit-verification",
        from_node_id="verifier-validation-region-new",
        from_port="verification_report",
        to_node_id=audit_id,
        to_port="verification_report_batch_1",
        accepted_record_selector={
            "record_type": "verification_report",
            "schema": "VerificationReport",
            "outcome": "passed",
            "record_id": "verification-verifier-validation-region-new-candidate-new-2",
        },
    )
    audit["ops"].extend(
        [
            {
                "op": "create_edge",
                "edge_id": "audit-requirement",
                "from_node_id": requirement,
                "from_port": "requirement",
                "to_node_id": audit_id,
                "to_port": "requirement_1",
            },
            {
                "op": "create_edge",
                "edge_id": "final-before-audit",
                "from_node_id": "check-final-invariant-region-new",
                "from_port": "check_result",
                "to_node_id": audit_id,
                "to_port": "dynamic_feature_acceptance",
                "required": True,
                "accepted_record_selector": {
                    "record_type": "check_result",
                    "schema": "CheckResult",
                    "status": "passed",
                },
            },
        ]
    )
    gap = instantiate_horizon_template("gap_analysis_region", region_id="region-new")
    gap["ops"][0]["node"]["base_snapshot_selection"] = "latest_accepted"
    if gap_case in {"mixed_any", "mixed_unrestricted"}:
        gap["ops"].append(
            {
                "op": "create_edge",
                "edge_id": "audit-to-gap-any",
                "from_node_id": audit_id,
                "from_port": "verification_report",
                "to_node_id": "planner-gap-region-new",
                "to_port": "verification_evidence",
                "required": False,
                "accepted_record_selector": {
                    "record_type": "any_of",
                    "selectors": [
                        {
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                            "outcome": "passed",
                        },
                        {
                            "record_type": "verification_report",
                            "schema": "VerificationReport",
                            "outcome": "failed",
                        },
                    ],
                },
            }
        )
        if gap_case == "mixed_unrestricted":
            gap["ops"][-1]["accepted_record_selector"]["selectors"][1].pop("outcome")
    _, run.events, run.projection = _accepted(
        run, [*ops, *final["ops"], *audit["ops"], *gap["ops"]]
    )
    unit = run.units()["region-new"].unit
    assert audit_id not in unit.member_node_ids

    recovered: str | None = None
    failed_first = False
    for _ in range(15):
        for node_id in run.tick():
            if node_id == "verifier-validation-region-new" and not failed_first:
                run.deliver(node_id, verdict="fail")
                failed_first = True
                if gap_case != "late_wildcard":
                    assert run.states()["planner-gap-region-new"] == "planned"
            elif node_id == "check-final-invariant-region-new":
                unit = run.units()["region-new"].unit
                assert unit.status == "closed" and unit.revision == 2
                lease = run.leases.pop(node_id)
                record = _check_record(
                    node_id, "region-new", unit.current_candidate_id, 2, lease, "pass"
                )
                result = run.command(
                    "submit_callback",
                    _callback_payload(node_id, lease, len(run.events) - 1, [record]),
                )
                assert any(event.event_type == "callback_accepted" for event in result.events)
                edge = {
                    "op": "create_edge",
                    "edge_id": "audit-gap",
                    "from_node_id": "*",
                    "from_node_kind": "verifier",
                    "from_node_role": "verifier",
                    "from_port": "verification_report",
                    "to_node_id": "planner-gap-region-new",
                    "to_port": "verification_evidence",
                    "required": False,
                    "accepted_record_selector": {
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                        "outcome": "failed",
                    },
                }
                if gap_case == "late_wildcard":
                    emitted = _submit(run, [edge], "late-audit-gap")
                    assert emitted[0].event_type == "graph_patch_accepted"
                    for event in emitted:
                        event = durable_event(event, len(run.events))
                        run.projection = reduce_event(
                            run.projection, event, enforce_relationships=True
                        )
                        run.events.append(event)
            elif node_id == audit_id:
                authority_before = task_region_snapshot_authority_view(run.projection)["region-new"]
                assert task_states_view(run.projection)["region-new"] == "accepted"
                members_before = {
                    member: node_states_view(run.projection)[member]
                    for member in unit.member_node_ids
                }
                lease = run.leases.pop(node_id)
                report = _verification_record(
                    node_id, "region-new", unit.current_candidate_id, "REQ-1", "fail"
                )
                result = run.command(
                    "submit_callback",
                    _callback_payload(node_id, lease, len(run.events) - 1, [report]),
                )
                assert any(event.event_type == "callback_accepted" for event in result.events)
                assert task_states_view(run.projection)["region-new"] == "accepted"
                assert task_region_snapshot_authority_view(run.projection)["region-new"] == (
                    authority_before
                )
                assert {
                    member: node_states_view(run.projection)[member]
                    for member in unit.member_node_ids
                } == members_before
            elif node_id.startswith("planner-recover-") or node_id == "planner-gap-region-new":
                recovered = node_id
            else:
                run.deliver(node_id)
        if recovered:
            break
    assert recovered == (
        "planner-recover-verification-verifier-final-audit-candidate-new-2"
        if gap_case == "late_wildcard"
        else "planner-gap-region-new"
    )
    binding = input_bindings_for_node_view(run.projection, recovered)["verification_evidence"]
    assert binding.record_ids == ["verification-verifier-final-audit-candidate-new-2"]
    replayed = build_projection(run.events)
    assert node_states_view(replayed)[recovered] == "running"
    assert task_units_view(replayed)["region-new"].unit == unit


@pytest.mark.parametrize(
    "mutation", ["missing_verifier", "cross_region", "wildcard", "wildcard_candidate"]
)
def test_incomplete_or_ambiguous_candidate_unit_is_rejected(mutation: str) -> None:
    run = started_run(steps=1)
    ops = _horizon_ops()
    if mutation == "missing_verifier":
        ops = [ops[0]]
    elif mutation == "cross_region":
        ops[1]["node"]["task_region_id"] = "other-region"
    else:
        ops[2]["from_node_id"] = "*"
        ops[2]["from_node_kind"] = "worker"
        ops[2]["from_node_role"] = "builder"
        if mutation == "wildcard_candidate":
            ops[2]["to_port"] = "candidate"
            ops[1]["node"]["task_region_id"] = "other-region"
            ops = [ops[1], ops[2]]
    result = _submit(run, ops, mutation)
    assert result[0].event_type == "graph_patch_rejected", result[0].payload
    assert all(item.event_type == "graph_patch_rejected" for item in result)


def test_read_only_worker_with_explicit_candidate_output_gets_a_unit() -> None:
    run = started_run(steps=1)
    worker = _horizon_ops()[0]
    worker["node"]["access_mode"] = "read_only"
    worker["node"]["effect_contract"] = "read_only_semantic"
    worker["node"]["outputs"] = [
        {
            "port": "candidate",
            "direction": "output",
            "schema": "ImplementationCandidate",
            "required": True,
        }
    ]
    _, _, projection = _accepted(run, [worker])
    unit = task_units_view(projection)["region-new"].unit
    assert unit.worker_node_id == "worker-implementation-region-new"
    assert not unit.evaluator_node_ids


def test_later_patch_cannot_add_an_evaluator_in_a_different_region() -> None:
    run = started_run(steps=1)
    worker = "worker-s-01-t-01"
    ops = [
        {
            "op": "create_node",
            "node": {
                "node_id": "detached-verifier",
                "kind": "verifier",
                "role": "verifier",
                "state": "planned",
                "task_region_id": "other-region",
                "rubric": ["Works"],
            },
        },
        {
            "op": "create_edge",
            "edge_id": "detached-edge",
            "from_node_id": worker,
            "from_port": "candidate",
            "to_node_id": "detached-verifier",
            "to_port": "candidate_under_test",
        },
    ]
    result = _submit(run, ops)
    assert result[0].event_type == "graph_patch_rejected", result[0].payload


def test_read_only_candidate_cannot_bind_a_preexisting_verifier() -> None:
    run = started_run(steps=1)
    ops = _horizon_ops()
    _, run.events, run.projection = _accepted(run, [ops[1]])
    ops[0]["node"]["access_mode"] = "read_only"
    ops[0]["node"]["effect_contract"] = "read_only_semantic"
    result = _submit(run, [ops[0], ops[2]], "split-read-only-unit")
    assert result[0].event_type == "graph_patch_rejected", result[0].payload
    assert "created with its worker" in result[0].payload["reason"]


def test_new_candidate_cannot_share_region_with_unbound_existing_evaluator() -> None:
    run = started_run(steps=1)
    ops = _horizon_ops()
    _, run.events, run.projection = _accepted(run, [ops[1]])
    worker = ops[0]
    worker["node"]["access_mode"] = "read_only"
    worker["node"]["effect_contract"] = "read_only_semantic"
    worker["node"]["outputs"] = [
        {
            "port": "candidate",
            "direction": "output",
            "schema": "ImplementationCandidate",
            "required": True,
        }
    ]
    result = _submit(run, [worker], "orphaned-existing-evaluator")
    assert result[0].event_type == "graph_patch_rejected", result[0].payload


def test_later_unit_cannot_reuse_a_candidate_prefix() -> None:
    run = started_run(steps=1)
    _, run.events, run.projection = _accepted(run, _horizon_ops())
    ops = _horizon_ops()
    for op in ops:
        if "node" in op:
            node = op["node"]
            node["node_id"] = node["node_id"].replace("region-new", "region-second")
            node["task_region_id"] = "region-second"
        if op.get("op") == "create_edge":
            op["edge_id"] += "-second"
            op["from_node_id"] = op["from_node_id"].replace("region-new", "region-second")
            op["to_node_id"] = op["to_node_id"].replace("region-new", "region-second")
    result = _submit(run, ops, "duplicate-candidate")
    assert result[0].event_type == "graph_patch_rejected", result[0].payload
    assert "candidate prefix" in result[0].payload["reason"]


@pytest.mark.parametrize("kind", ["planner", "revision_attempt"])
def test_existing_unit_rejects_other_executables_and_composite_attempt(kind: str) -> None:
    run = started_run(steps=1)
    region_id = next(iter(task_units_view(run.projection)))
    if kind == "planner":
        ops = [
            {
                "op": "create_node",
                "node": {
                    "node_id": "extra-planner",
                    "kind": "planner",
                    "role": "planner",
                    "task_region_id": region_id,
                    "state": "planned",
                },
            }
        ]
    else:
        ops = [
            {
                "op": "create_revision_attempt",
                "task_region_id": region_id,
                "failed_candidate_id": "old-candidate",
                "worker_node": {
                    "node_id": "replacement-worker",
                    "kind": "worker",
                    "role": "builder",
                    "candidate_id": "replacement-candidate",
                    "objective": "Make the change",
                    "access_mode": "write",
                    "effect_contract": "effectful_write",
                    "acceptance": ["Works"],
                },
                "verifier_node": {
                    "node_id": "replacement-verifier",
                    "kind": "verifier",
                    "role": "verifier",
                    "rubric": ["Works"],
                },
            },
            {
                "op": "create_edge",
                "edge_id": "replacement-candidate-edge",
                "from_node_id": "replacement-worker",
                "from_port": "candidate",
                "to_node_id": "replacement-verifier",
                "to_port": "candidate_under_test",
            },
        ]
    result = _submit(run, ops)
    assert result[0].event_type == "graph_patch_rejected", result[0].payload


@pytest.mark.parametrize("mutation", ["add", "retire", "rewire_in", "rewire_out", "authority"])
def test_rejected_patch_cannot_mutate_a_unit_or_rewire_submitted_members(mutation: str) -> None:
    run = started_run(steps=1)
    worker = "worker-s-01-t-01"
    verifier = "verifier-s-01-t-01"
    region_id = next(iter(task_units_view(run.projection)))
    if mutation == "add":
        ops = [
            {
                "op": "create_node",
                "node": {
                    "node_id": "extra-verifier",
                    "kind": "verifier",
                    "role": "verifier",
                    "state": "planned",
                    "task_region_id": region_id,
                    "rubric": ["Works"],
                },
            }
        ]
    elif mutation == "retire":
        ops = [{"op": "retire_node", "node_id": verifier}]
    else:
        assert run.tick() == [worker]
        run.deliver(worker)
        if mutation == "rewire_in":
            ops = [
                {
                    "op": "create_edge",
                    "edge_id": "late-edge",
                    "from_node_id": "routine-snapshot",
                    "from_port": "snapshot",
                    "to_node_id": worker,
                    "to_port": "routine_snapshot",
                    "required": True,
                }
            ]
        elif mutation == "rewire_out":
            ops = [
                {
                    "op": "create_edge",
                    "edge_id": "late-edge",
                    "from_node_id": worker,
                    "from_port": "candidate",
                    "to_node_id": verifier,
                    "to_port": "candidate_under_test",
                    "required": True,
                }
            ]
        else:
            ops = [{"op": "set_allowed_actions", "node_id": worker, "allowed_actions": []}]
    before = run.projection
    result = _submit(run, ops, f"reject-{mutation}")
    assert result[0].event_type == "graph_patch_rejected", result[0].payload
    after = before
    for item in result:
        after = reduce_event(after, durable_event(item, len(run.events)))
    assert after.nodes == before.nodes
    assert after.topology == before.topology
    assert task_units_view(after) == task_units_view(before)


def test_planner_patch_runs_unit_oracle_and_replays_after_acceptance_and_rejection() -> None:
    run = started_run(steps=1, oracle=True)
    oracle = run.after_command[0]
    for patch_id, ops, expected in (
        ("valid-unit", _horizon_ops(), "graph_patch_accepted"),
        ("duplicate-unit", _horizon_ops(), "graph_patch_rejected"),
    ):
        before = run.projection
        emitted = _submit(run, ops, patch_id)
        assert emitted[0].event_type == expected
        positioned = []
        for item in emitted:
            item = durable_event(item, len(run.events))
            run.projection = reduce_event(run.projection, item, enforce_relationships=True)
            run.events.append(item)
            positioned.append(item)
        oracle(run, CommandResult("submit_patch", positioned))
        if expected == "graph_patch_rejected":
            assert run.projection.nodes == before.nodes
            assert run.projection.topology == before.topology
            assert task_units_view(run.projection) == task_units_view(before)
        assert build_projection(run.events) == run.projection


class GrowingPatchMachine(RuleBasedStateMachine):
    """Grow a graph through planner admission and replay the whole history."""

    def __init__(self) -> None:
        super().__init__()
        self.run = started_run(steps=1, oracle=True)
        self.oracle = self.run.after_command[0]
        self.count = 0
        self.observer_count = 0

    def teardown(self) -> None:
        assert build_projection(self.run.events) == self.run.projection

    def _patch(self, ops: list[dict[str, Any]], *, patch_id: str, accepted: bool) -> list[Any]:
        return _checked_patch(self.run, ops, patch_id=patch_id, accepted=accepted)

    @rule(valid=st.booleans())
    def patch(self, valid: bool) -> None:
        self.count += 1
        ops = json.loads(
            json.dumps(_horizon_ops())
            .replace("region-new", f"region-{self.count}")
            .replace("candidate-new", f"candidate-{self.count}")
            .replace("worker-to-check", f"worker-to-check-{self.count}")
        )
        for target in (
            f"worker-implementation-region-{self.count}",
            f"verifier-validation-region-{self.count}",
        ):
            ops.append(
                {
                    "op": "create_edge",
                    "edge_id": f"requirement-{target}",
                    "from_node_id": "requirement-s-01-t-01-req-1",
                    "from_port": "requirement",
                    "to_node_id": target,
                    "to_port": "requirement_1",
                }
            )
        for op in ops:
            if op.get("op") == "create_node" and op["node"].get("kind") in {"verifier", "check"}:
                op["node"]["base_snapshot_selection"] = "candidate_under_test"
        if not valid:
            ops[0]["node"]["state"] = "running"
        emitted = self._patch(ops, patch_id=f"patch-{self.count}", accepted=valid)
        if valid:
            declarations = [event for event in emitted if event.event_type == "task_unit_declared"]
            assert len(declarations) == 1
            facts = task_units_view(self.run.projection)[f"region-{self.count}"]
            created = {
                event.payload["node_id"] for event in emitted if event.event_type == "node_created"
            }
            assert set(facts.unit.member_node_ids) <= created

    def successor(self, region_id: str, *, accepted: bool) -> str:
        """Patch in a planner that consumes the accepted verifier report."""
        self.observer_count += 1
        node_id = f"planner-observer-{self.observer_count}"
        edge_id = f"successor-edge-{self.observer_count}"
        self._patch(
            [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": node_id,
                        "kind": "planner",
                        "role": "planner",
                        "state": "planned",
                        "base_snapshot_selection": "latest_accepted",
                        "inputs": [
                            {
                                "port": "verification_report",
                                "direction": "input",
                                "schema": "VerificationReport",
                                "required": True,
                            }
                        ],
                    },
                },
                {
                    "op": "create_edge",
                    "edge_id": edge_id,
                    "from_node_id": f"verifier-validation-{region_id}",
                    "from_port": "verification_report",
                    "to_node_id": node_id,
                    "to_port": "verification_report",
                    "required": True,
                    "accepted_record_selector": {
                        "record_type": "verification_report",
                        "schema": "VerificationReport",
                        "outcome": "passed",
                    },
                },
            ],
            patch_id=f"successor-{self.observer_count}",
            accepted=accepted,
        )
        return node_id

    @rule(unit_index=st.integers(min_value=1, max_value=8))
    def patch_successor(self, unit_index: int) -> None:
        region_id = f"region-{unit_index}"
        if region_id not in task_units_view(self.run.projection):
            return
        verifier = f"verifier-validation-{region_id}"
        self.successor(region_id, accepted=self.run.states()[verifier] != "submitted")

    @rule(verdict=st.sampled_from(["pass", "fail"]))
    def advance(self, verdict: str) -> None:
        members = {
            node_id
            for facts in task_units_view(self.run.projection).values()
            for node_id in facts.unit.member_node_ids
        }
        if not members.intersection(self.run.leases):
            self.run.tick(base_snapshot_id="routine-snapshot-record")
        leased_members = members.intersection(self.run.leases)
        if leased_members:
            node_id = sorted(leased_members)[0]
            result = self.run.deliver(node_id, verdict=verdict)
            assert not any(item.event_type.endswith("_rejected") for item in result.events)


GrowingPatchMachine.TestCase.settings = settings(
    max_examples=10, stateful_step_count=8, deadline=None, derandomize=True
)
test_growing_patch_machine = GrowingPatchMachine.TestCase


def test_growing_patch_machine_reopens_and_closes_after_check_failure() -> None:
    machine = GrowingPatchMachine()
    machine.patch(True)
    machine.patch(False)
    run = machine.run
    for _ in range(2):
        machine.advance("pass")
    machine.advance("pass")
    machine.advance("pass")
    run.tick(base_snapshot_id="routine-snapshot-record")
    verifier = "verifier-validation-region-1"
    check = "check-region-1"
    assert {verifier, check} <= run.leases.keys()
    run.deliver(verifier, verdict="pass")
    assert task_units_view(run.projection)["region-1"].unit.revision == 1
    run.deliver(check, verdict="fail")
    assert task_units_view(run.projection)["region-1"].unit.revision == 2
    machine.patch(False)
    for _ in range(3):
        machine.advance("pass")
    assert task_units_view(run.projection)["region-1"].unit.status == "closed"
    machine.patch(True)
    assert "region-4" in task_units_view(run.projection)
    assert build_projection(run.events) == run.projection


def test_growing_graph_successors_wait_for_the_revised_candidate() -> None:
    """Patches accepted before, during, and after revision bind only accepted evidence."""
    machine = GrowingPatchMachine()
    machine.patch(True)
    first_unit = "region-1"
    first_worker = f"worker-implementation-{first_unit}"
    verifier = f"verifier-validation-{first_unit}"
    check = f"check-{first_unit}"
    before = machine.successor(first_unit, accepted=True)
    machine._patch(
        [{"op": "retire_node", "node_id": verifier}],
        patch_id="reject-retirement-planned",
        accepted=False,
    )
    machine.patch(True)
    run = machine.run
    assert {"region-1", "region-2"} <= run.units().keys()
    assert not input_bindings_for_node_view(run.projection, before)

    # Drive the real scheduler until both candidate-bound evaluators have
    # leases. Other units can finish independently while this one is pending.
    for _ in range(30):
        if {verifier, check} <= run.leases.keys():
            break
        run.tick(base_snapshot_id="routine-snapshot-record")
        assert before not in run.leases
        members = {node for facts in run.units().values() for node in facts.unit.member_node_ids}
        for node in sorted(members.intersection(run.leases) - {verifier, check}):
            assert not rejections(run.deliver(node))
    assert {verifier, check} <= run.leases.keys()
    first_candidate = run.units()[first_unit].unit.current_candidate_id
    first_snapshot = run.units()[first_unit].current_candidate_snapshot_id
    assert first_snapshot is not None

    passing = run.deliver(verifier, verdict="pass")
    assert not rejections(passing)
    assert run.units()[first_unit].unit.revision == 1
    assert run.states()[check] == "running"
    machine.successor(first_unit, accepted=False)
    machine.patch(True)  # A new independent unit can still arrive while submitted.
    assert "region-3" in run.units()
    run.tick(base_snapshot_id="routine-snapshot-record")
    assert before not in run.leases
    failure = run.deliver(check, verdict="fail")
    opened = [event for event in failure.events if event.event_type == "task_revision_opened"]
    assert len(opened) == 1
    assert opened[0].payload["base_snapshot_id"] == first_snapshot
    assert run.units()[first_unit].unit.revision == 2
    during = machine.successor(first_unit, accepted=True)
    machine._patch(
        [{"op": "retire_node", "node_id": verifier}],
        patch_id="reject-retirement-revising",
        accepted=False,
    )
    assert not input_bindings_for_node_view(run.projection, before)
    assert not input_bindings_for_node_view(run.projection, during)

    revision_worker_seen = False
    for _ in range(40):
        if run.units()[first_unit].unit.status == "closed":
            break
        run.tick(base_snapshot_id="routine-snapshot-record")
        assert before not in run.leases and during not in run.leases
        members = {node for facts in run.units().values() for node in facts.unit.member_node_ids}
        for node in sorted(members.intersection(run.leases)):
            if node == first_worker:
                revision_worker_seen = True
                assert run.leases[node]["base_snapshot_id"] == first_snapshot
            assert not rejections(run.deliver(node, verdict="pass"))
    unit = run.units()[first_unit].unit
    assert revision_worker_seen and unit.status == "closed"
    assert unit.revision == 2
    assert unit.accepted_candidate_id != first_candidate
    accepted_candidate = unit.accepted_candidate_id
    accepted_report = f"verification-{verifier}-{accepted_candidate}"
    accepted_check = f"check-result-{check}-{accepted_candidate}"
    records = output_record_payloads_view(run.projection)
    assert records[accepted_report].candidate_id == accepted_candidate
    assert records[accepted_check].candidate_id == accepted_candidate
    for observer in (before, during):
        binding = input_bindings_for_node_view(run.projection, observer)["verification_report"]
        assert binding.record_ids == [accepted_report]
    after = machine.successor(first_unit, accepted=True)
    machine._patch(
        [{"op": "retire_node", "node_id": verifier}],
        patch_id="reject-retirement-closed",
        accepted=False,
    )
    assert input_bindings_for_node_view(run.projection, after)[
        "verification_report"
    ].record_ids == [accepted_report]
    # Binding is not enough: the real scheduler must now lease each successor
    # against the accepted candidate's exact snapshot.
    accepted_snapshot = run.units()[first_unit].current_candidate_snapshot_id
    assert accepted_snapshot is not None
    remaining = {before, during, after}
    for _ in range(30):
        if not remaining:
            break
        run.tick(base_snapshot_id="routine-snapshot-record")
        for node in sorted(remaining.intersection(run.leases)):
            assert run.leases[node]["base_snapshot_id"] == accepted_snapshot
            lease = run.leases.pop(node)
            result = run.command(
                "submit_callback", _callback_payload(node, lease, len(run.events) - 1, [])
            )
            assert not rejections(result)
            remaining.remove(node)
        members = {node for facts in run.units().values() for node in facts.unit.member_node_ids}
        for node in sorted(members.intersection(run.leases)):
            assert not rejections(run.deliver(node))
    assert not remaining
    assert build_projection(run.events) == run.projection


@pytest.mark.parametrize("kind", sorted(EXECUTABLE_NODE_KINDS))
def test_unit_invariant_oracle_rejects_a_new_executable_inside_an_existing_unit(
    kind: str,
) -> None:
    """Negative control: an illegal event is detected, without accepting it."""
    machine = GrowingPatchMachine()
    machine.patch(True)
    before = _accepted_graph_facts(machine.run.projection)
    history = tuple(machine.run.events)
    forged = graph_event(
        "node_created",
        {"node_id": f"illegal-{kind}", "kind": kind, "task_region_id": "region-1"},
    )
    with pytest.raises(AssertionError, match=f"I7: illegal-{kind} created inside unit region"):
        machine.oracle(machine.run, CommandResult("negative_control", [forged]))
    assert _accepted_graph_facts(machine.run.projection) == before
    assert tuple(machine.run.events) == history


def test_unit_invariant_oracle_rejects_revision_on_the_wrong_candidate_snapshot() -> None:
    """The opener and lease cannot agree on the same incorrect base."""
    run = started_run(steps=1, oracle=True)
    oracle = run.after_command[0]
    assert run.tick() == ["worker-s-01-t-01"]
    run.deliver("worker-s-01-t-01")
    assert set(run.tick()) == {
        "verifier-s-01-t-01",
        "check-s-01-t-01-auto_verify-lint",
    }
    run.deliver("verifier-s-01-t-01", verdict="pass")
    previous = dict(oracle.previous)
    result = run.deliver("check-s-01-t-01-auto_verify-lint", verdict="fail")
    opened = next(event for event in result.events if event.event_type == "task_revision_opened")
    forged = opened.model_copy(update={"payload": {**opened.payload, "base_snapshot_id": "wrong"}})
    probe = UnitInvariantOracle(previous=previous)
    with pytest.raises(AssertionError, match="I5: .*previous candidate snapshot"):
        probe(run, CommandResult("negative_control", [forged]))


def test_unit_invariant_oracle_rejects_wildcard_final_edge_from_nonmember() -> None:
    """Negative control checks wildcard expansion without accepting a fake graph."""
    edge = EdgeProjection(
        edge_id="final-wildcard",
        from_node_id="*",
        from_node_kind="verifier",
        from_node_role="verifier",
        from_port="verification_report",
        to_node_id="final-check",
        to_port="verification_report",
    )
    facts = {
        "regions": {"rogue-verifier": "unit-1"},
        "kinds": {"rogue-verifier": "verifier"},
        "roles": {"rogue-verifier": "verifier"},
        "members": {"worker-1", "verifier-1"},
        "unit_ids": {"unit-1"},
        "is_step_order": False,
    }
    with pytest.raises(AssertionError, match="I7: edge final-wildcard.*rogue-verifier"):
        UnitInvariantOracle._check_dependency_sources(edge, **facts)
    facts["roles"] = {"rogue-verifier": "other-role"}
    UnitInvariantOracle._check_dependency_sources(edge, **facts)


def test_growing_planner_unit_exhausts_after_repeated_failed_checks() -> None:
    machine = GrowingPatchMachine()
    machine.patch(True)
    run = machine.run
    unit_id = "region-1"
    check = f"check-{unit_id}"
    failures = 0
    for _ in range(60):
        if run.units()[unit_id].unit.status == "escalating":
            break
        run.tick(base_snapshot_id="routine-snapshot-record")
        members = {node for facts in run.units().values() for node in facts.unit.member_node_ids}
        for node in sorted(members.intersection(run.leases)):
            result = run.deliver(node, verdict="fail" if node == check else "pass")
            assert not rejections(result)
            failures += node == check
    unit = run.units()[unit_id].unit
    assert unit.status == "escalating"
    run.tick(base_snapshot_id="routine-snapshot-record")
    escalation = next(
        node for node in run.leases if node_kinds_view(run.projection)[node] == "oversight"
    )
    assert not rejections(run.deliver(escalation, verdict="fail"))
    unit = run.units()[unit_id].unit
    assert unit.status == "exhausted"
    assert failures == unit.revision_budget
    exhausted = [
        event.payload for event in run.events if event.event_type == "task_revision_exhausted"
    ]
    assert exhausted
    assert all(event["unit_id"] == unit_id for event in exhausted)
    assert any(
        record_id.startswith("check-result-")
        for event in exhausted
        for record_id in event["source_record_ids"]
    )
    assert any(
        record_id.startswith("escalation-plan-")
        for event in exhausted
        for record_id in event["source_record_ids"]
    )
    assert build_projection(run.events) == run.projection


def test_unit_invariant_oracle_detects_stranded_escalation_planner() -> None:
    """Dropping the real decision event must not leave a completed planner in charge."""
    machine = GrowingPatchMachine()
    machine.patch(True)
    run = machine.run
    unit_id = "region-1"
    check = f"check-{unit_id}"
    for _ in range(60):
        if run.units()[unit_id].unit.status == "escalating":
            break
        run.tick(base_snapshot_id="routine-snapshot-record")
        members = {node for facts in run.units().values() for node in facts.unit.member_node_ids}
        for node in sorted(members.intersection(run.leases)):
            assert not rejections(run.deliver(node, verdict="fail" if node == check else "pass"))
    assert run.units()[unit_id].unit.status == "escalating"
    run.tick(base_snapshot_id="routine-snapshot-record")
    planner = run.units()[unit_id].unit.escalation_node_id
    assert planner is not None and planner in run.leases
    before, history = run.projection, list(run.events)
    result = run.deliver(planner, verdict="fail")
    assert run.units()[unit_id].unit.status == "exhausted"
    assert result.events[-1].event_type == "task_revision_exhausted"

    # Negative control only: reduce the actual callback without its final
    # decision event in a separate run. The live command remains untouched.
    partial = result.events[:-1]
    probe = UnitRun(run.routine, run_id=run.run_id, projection=before, events=history)
    for event in partial:
        probe.projection = reduce_event(probe.projection, event, enforce_relationships=True)
        probe.events.append(event)
    assert probe.units()[unit_id].unit.status == "escalating"
    assert probe.states()[planner] == "completed"
    with pytest.raises(AssertionError, match="I3: .*escalation planner"):
        UnitInvariantOracle()(probe, CommandResult("submit_callback", partial))


_ROUTINE_ROOT = Path(__file__).resolve().parents[2] / "routines"
_SHIPPED_ROUTINES = sorted(
    [
        *_ROUTINE_ROOT.glob("*.yaml"),
        *_ROUTINE_ROOT.glob("*.yml"),
        *_ROUTINE_ROOT.glob("*/routine.yaml"),
        *_ROUTINE_ROOT.glob("*/routine.yml"),
        *_ROUTINE_ROOT.glob("_archived/*/routine.yaml"),
        *_ROUTINE_ROOT.glob("_archived/*/routine.yml"),
    ]
)


# One small routine per compiled shape. Growing a larger routine of the same
# shape repeats one admission path over more copies of it.
_SHAPE_ROUTINES = (
    "demo-task.yaml",
    "quick-change/routine.yaml",
    "dynamic-graph-feature/routine.yaml",
    "read-inventory/routine.yaml",
    "compare-inventories/routine.yaml",
    "compare-inventories-local/routine.yaml",
    "feature-delivery-fixed/routine.yaml",
)


def _launchable(path: Path) -> tuple[RoutineConfig, dict[str, Any]]:
    """A shipped routine and the run config that approves its program commands."""
    routine = load_routine_from_path(path)
    program = routine.graph
    if not program:
        return routine, {}
    if isinstance(program, CodingProgram):
        names = set(program.checks).union(*(w.checks for w in program.work))
    else:
        names = {node.binding for node in program.nodes.values() if node.binding}
    approved = {name: ProgramCommand(argv=[sys.executable, "-c", "print('{}')"]) for name in names}
    return routine, {
        "_program_commands": program.bind_commands(approved),
        "acceptance_command_timeout_seconds": 180,
    }


def _compiled_graph(routine: RoutineConfig, launch: dict[str, Any]) -> GraphProjection:
    """Fold a routine's compiled events as the durable store would append them."""
    compiled = compile_routine(
        routine,
        FakeClock(),
        SequentialIdGenerator(),
        run_id=f"inventory-{routine.id}",
        run_config=launch,
        task_units=True,
    )
    projection = initial_projection()
    for position, event in enumerate(compiled):
        projection = reduce_event(
            projection, durable_event(event, position), enforce_relationships=True
        )
    return projection


def _shape(projection: GraphProjection) -> frozenset[tuple[object, ...]]:
    """Which kinds of nodes, edges and units a graph has, without names or counts."""
    kinds, roles = node_kinds_view(projection), node_roles_view(projection)
    units = task_units_view(projection).values()
    return frozenset(
        {
            *((kind, roles.get(node_id)) for node_id, kind in kinds.items()),
            *(
                (
                    kinds.get(edge.from_node_id, edge.from_node_id),
                    edge.from_port,
                    kinds[edge.to_node_id],
                    re.sub(r"_(requirement-.*|\d+)$", "", edge.to_port),
                    edge.dependency_type,
                )
                for edge in edges_view(projection).values()
            ),
            *(
                ("unit", *sorted({kinds[member] for member in facts.unit.member_node_ids}))
                for facts in units
            ),
        }
    )


@pytest.fixture(scope="module")
def grown_shapes() -> list[frozenset[tuple[object, ...]]]:
    return [_shape(_compiled_graph(*_launchable(_ROUTINE_ROOT / name))) for name in _SHAPE_ROUTINES]


@pytest.mark.parametrize(
    "path", _SHIPPED_ROUTINES, ids=lambda path: str(path.relative_to(_ROUTINE_ROOT))
)
def test_shipped_routines_compile_to_a_shape_whose_growth_is_tested(
    path: Path, grown_shapes: list[frozenset[tuple[object, ...]]]
) -> None:
    """Inventory disk candidates, including invalid files omitted by discovery."""
    try:
        routine, launch = _launchable(path)
        validate_graph_routine(routine, task_units=True, run_config=launch)
    except RoutineValidationError as exc:
        # This known invalid file must not disappear from the inventory. If it
        # is fixed, it follows the same acceptance path as every other routine.
        assert path.relative_to(_ROUTINE_ROOT).as_posix() == "per-model-yaml/routine.yaml"
        assert "step IDs must be unique" in str(exc)
        return
    except ValueError as exc:
        # Archived legacy transition semantics are not admitted by the graph.
        assert "_archived" in path.parts
        assert "transitions is unsupported by graph execution" in str(exc)
        return

    graph = _compiled_graph(routine, launch)
    if routine.steps:
        assert len(task_units_view(graph)) == sum(len(step.tasks) for step in routine.steps)
    shape = _shape(graph)
    assert any(shape <= grown for grown in grown_shapes), (
        f"no routine in _SHAPE_ROUTINES has this shape: {sorted(map(str, shape))}"
    )


@pytest.mark.parametrize("name", _SHAPE_ROUTINES)
def test_every_shipped_graph_shape_accepts_and_replays_growing_unit_patches(name: str) -> None:
    routine, launch = _launchable(_ROUTINE_ROOT / name)
    run = UnitRun(routine, run_id=f"inventory-{routine.id}", run_config=launch)
    run.after_command.append(UnitInvariantOracle())
    run.start()
    accepted = _checked_patch(run, _horizon_ops(), patch_id="inventory-valid", accepted=True)
    assert any(event.event_type == "task_unit_declared" for event in accepted)
    assert "region-new" in task_units_view(run.projection)
    _checked_patch(run, _horizon_ops(), patch_id="inventory-duplicate", accepted=False)
    run.tick(base_snapshot_id="routine-snapshot-record")
    assert build_projection(run.events) == run.projection
