"""Planner patches declare fixed task-unit membership at the command boundary."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from orchestrator.graph import (
    Actor,
    ActorKind,
    PatchCommandContext,
    apply_command,
    build_projection,
    input_bindings_for_node_view,
    node_payload_view,
    node_states_view,
    reduce_event,
    task_units_view,
)
from orchestrator.graph_runtime import instantiate_horizon_template
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    durable_event,
    unit_routine,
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


def test_horizon_patch_declares_worker_and_bound_evaluators_atomically_and_replays() -> None:
    run = UnitRun(unit_routine(steps=1)).start()
    emitted, events, projection = _accepted(run, _horizon_ops())
    declarations = [event for event in emitted if event.event_type == "task_unit_declared"]
    assert len(declarations) == 1
    unit = task_units_view(projection)["region-new"].unit
    assert unit.worker_node_id == "worker-implementation-region-new"
    assert set(unit.evaluator_node_ids) == {"verifier-validation-region-new", "check-region-new"}
    assert (
        unit.current_candidate_id
        == node_payload_view(projection, unit.worker_node_id)["candidate_id"]
    )
    assert task_units_view(build_projection(events))["region-new"].unit == unit


@pytest.mark.parametrize("node_index", [0, 1, 3], ids=["worker", "verifier", "check"])
@pytest.mark.parametrize("state", ["ready", "running", "submitted", "completed", "failed"])
def test_new_unit_members_must_begin_planned_without_changing_the_graph(
    node_index: int, state: str
) -> None:
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
    ops = _horizon_ops()
    ops[2]["accepted_record_selector"]["record_id"] = "some-other-candidate"
    result = _submit(run, ops, "wrong-candidate")
    assert result[0].event_type == "graph_patch_rejected", result[0].payload


def test_candidate_selector_for_first_attempt_is_not_pinned_to_that_attempt() -> None:
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
    ops = _horizon_ops()
    edge = ops[edge_index]
    if invalid == "optional":
        edge["required"] = False
    elif invalid == "state_dependency":
        edge["dependency_type"] = "state_dependency"
    else:
        edge["to_port"] = "candidate"
    before = run.projection
    result = _submit(run, ops, f"reject-{invalid}-{edge_index}")
    assert [event.event_type for event in result] == ["graph_patch_rejected"]
    after = reduce_event(before, durable_event(result[0], len(run.events)))
    assert after.nodes == before.nodes
    assert after.topology == before.topology
    assert task_units_view(after) == task_units_view(before)


@pytest.mark.parametrize("edge_index", [2, 4], ids=["verifier", "check"])
def test_optional_duplicate_candidate_edge_cannot_weaken_a_unit(edge_index: int) -> None:
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1), task_units=False).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1), task_units=False).start()
    emitted, _, projection = _accepted(run, _horizon_ops())
    assert not any(item.event_type == "task_unit_declared" for item in emitted)
    assert not task_units_view(projection)
    assert (
        node_payload_view(projection, "worker-implementation-region-new")["candidate_id"]
        == "candidate-new"
    )


@pytest.mark.parametrize("edge_change", ["optional", "state_dependency", "candidate_alias"])
def test_legacy_candidate_edges_keep_their_existing_admission(edge_change: str) -> None:
    run = UnitRun(unit_routine(steps=1), task_units=False).start()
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
    run = UnitRun(unit_routine(steps=1), task_units=had_unit).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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


@pytest.mark.parametrize("final_outcome", ["fail", "pass"])
@pytest.mark.parametrize(
    "source_kind",
    [
        "unit",
        "unit_check",
        "mixed",
        "wildcard",
        "backfill",
        "late_mixed",
        "late_live",
        "late_final",
        "nonunit_backfill",
    ],
)
def test_task_unit_closes_while_workflow_final_invariant_is_pending(
    source_kind: str, final_outcome: str
) -> None:
    run = UnitRun(unit_routine(steps=1)).start()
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
    if source_kind in {"mixed", "late_mixed", "late_live", "late_final", "nonunit_backfill"} or (
        source_kind == "wildcard" and final_outcome == "pass"
    ):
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
    run = UnitRun(unit_routine(steps=1)).start()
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
                lease = run.leases.pop(node_id)
                report = _verification_record(
                    node_id, "region-new", unit.current_candidate_id, "REQ-1", "fail"
                )
                result = run.command(
                    "submit_callback",
                    _callback_payload(node_id, lease, len(run.events) - 1, [report]),
                )
                assert any(event.event_type == "callback_accepted" for event in result.events)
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
    ops = _horizon_ops()
    _, run.events, run.projection = _accepted(run, [ops[1]])
    ops[0]["node"]["access_mode"] = "read_only"
    ops[0]["node"]["effect_contract"] = "read_only_semantic"
    result = _submit(run, [ops[0], ops[2]], "split-read-only-unit")
    assert result[0].event_type == "graph_patch_rejected", result[0].payload
    assert "created with its worker" in result[0].payload["reason"]


def test_new_candidate_cannot_share_region_with_unbound_existing_evaluator() -> None:
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
    run = UnitRun(unit_routine(steps=1)).start()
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
