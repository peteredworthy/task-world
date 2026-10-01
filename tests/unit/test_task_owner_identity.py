"""Routine owner keys stay lossless through graph compilation and presentation."""

from uuid import UUID

import pytest
from pydantic import ValidationError

from orchestrator.config import RoutineConfig, StepConfig, TaskConfig
from orchestrator.graph import FakeClock, SequentialIdGenerator, compile_routine, build_projection
from tests.unit.graph_test_utils import apply_command, event, patch_command_context


def collision_routine() -> RoutineConfig:
    return RoutineConfig(
        id="owner-identity",
        name="Owner identity",
        steps=[
            StepConfig(id="a/b", title="First step", tasks=[TaskConfig(id="c", title="First")]),
            StepConfig(id="a", title="Second step", tasks=[TaskConfig(id="b/c", title="Second")]),
        ],
    )


def worker_regions(routine: RoutineConfig, run_id: str) -> dict[tuple[str, str], str]:
    events = compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id=run_id)
    return {
        (event.payload["step_id"], event.payload["task_id"]): event.payload["task_region_id"]
        for event in events
        if event.event_type == "node_created" and event.payload.get("kind") == "worker"
    }


@pytest.mark.graph_qualification
def test_slash_owner_pairs_compile_to_distinct_stable_opaque_regions() -> None:
    routine = collision_routine()
    regions = worker_regions(routine, "run-one")
    assert len(set(regions.values())) == 2
    assert all(UUID(region).version == 5 for region in regions.values())
    routine.name = "Renamed routine"
    for step in routine.steps:
        step.title = "Renamed step"
        step.tasks[0].title = "Renamed task"
    reparsed = RoutineConfig.model_validate_json(routine.model_dump_json())
    assert worker_regions(reparsed, "run-two") == regions


def test_duplicate_step_and_task_definitions_are_rejected() -> None:
    task = TaskConfig(id="same", title="A task")
    with pytest.raises(ValidationError, match="task IDs must be unique"):
        StepConfig(id="step", title="Step", tasks=[task, task.model_copy()])
    step = StepConfig(id="same", title="A step", tasks=[task])
    with pytest.raises(ValidationError, match="step IDs must be unique"):
        RoutineConfig(id="routine", name="Routine", steps=[step, step.model_copy()])


@pytest.mark.graph_qualification
def test_planner_step_slug_collisions_are_rejected_before_seeding() -> None:
    routine = RoutineConfig(
        id="planner-collision",
        name="Planner collision",
        steps=[StepConfig(id=step_id, title=step_id, kind="planner") for step_id in ["a/b", "a-b"]],
    )
    with pytest.raises(ValueError, match="duplicate graph.*node"):
        compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id="run")


@pytest.mark.graph_qualification
def test_positional_node_suffix_cannot_collide_with_a_third_declared_owner() -> None:
    routine = collision_routine()
    routine.steps.append(
        StepConfig(id="01-a", title="Third", tasks=[TaskConfig(id="b-c-01", title="Third")])
    )
    with pytest.raises(ValueError, match="duplicate graph.*node"):
        compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id="run")


@pytest.mark.parametrize(
    "identifier", ["", " ", "../task", "a/../b", "a\\b", "a\n", "a\x00", "{{owner}}"]
)
def test_owner_ids_reject_empty_control_and_traversal(identifier: str) -> None:
    with pytest.raises(ValidationError):
        TaskConfig(id=identifier, title="Task")
    with pytest.raises(ValidationError):
        StepConfig(id=identifier, title="Step", tasks=[TaskConfig(id="task", title="Task")])


@pytest.mark.graph_qualification
def test_dynamic_admission_stamps_owners_and_revisions_preserve_them() -> None:
    events = [event("node_created", {"node_id": "planner", "kind": "planner", "step_id": "a/b"})]
    output = apply_command(
        build_projection(events),
        events,
        "submit_patch",
        {
            "patch_id": "create",
            "base_graph_position": 0,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "worker",
                        "kind": "worker",
                        "role": "builder",
                        "task_region_id": "dynamic/region",
                        "objective": "Implement",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "acceptance": ["Done"],
                    },
                },
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "verifier",
                        "kind": "verifier",
                        "role": "verifier",
                        "task_region_id": "dynamic/region",
                    },
                },
            ],
        },
        patch_command_context(events, proposed_by_node_id="planner", actor_role="planner"),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert output[0].event_type == "graph_patch_accepted", str(output[0].payload)
    nodes = [item.payload for item in output if item.event_type == "node_created"]
    assert [(node["step_id"], node["task_id"]) for node in nodes] == [("a/b", "dynamic/region")] * 2
    events.extend(
        item.model_copy(update={"position": index}) for index, item in enumerate(output, start=1)
    )
    revision = apply_command(
        build_projection(events),
        events,
        "submit_patch",
        {
            "patch_id": "revise",
            "base_graph_position": events[-1].position,
            "ops": [
                {
                    "op": "create_revision_attempt",
                    "task_region_id": "dynamic/region",
                    "worker_node": {
                        "node_id": "revised-worker",
                        "kind": "worker",
                        "role": "builder",
                        "objective": "Revise",
                        "access_mode": "write",
                        "effect_contract": "effectful_write",
                        "acceptance": ["Fixed"],
                    },
                    "verifier_node": {
                        "node_id": "revised-verifier",
                        "kind": "verifier",
                        "role": "verifier",
                    },
                },
            ],
        },
        patch_command_context(events, proposed_by_node_id="planner", actor_role="oversight"),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert revision[0].event_type == "graph_patch_accepted", revision[0].payload
    assert {
        (item.payload["step_id"], item.payload["task_id"])
        for item in revision
        if item.event_type == "node_created"
    } == {("a/b", "dynamic/region")}


@pytest.mark.graph_qualification
def test_admission_rejects_region_reassignment_and_duplicate_explicit_owners() -> None:
    events = [
        event(
            "node_created",
            {
                "node_id": "original",
                "kind": "worker",
                "task_region_id": "region",
                "step_id": "a/b",
                "task_id": "c",
            },
        )
    ]
    for region, step, task in [("region", "a", "b/c"), ("other-region", "a/b", "c")]:
        output = apply_command(
            build_projection(events),
            events,
            "submit_patch",
            {
                "patch_id": "conflicting",
                "base_graph_position": 0,
                "ops": [
                    {
                        "op": "create_node",
                        "node": {
                            "node_id": "conflict",
                            "kind": "worker",
                            "task_region_id": region,
                            "step_id": step,
                            "task_id": task,
                        },
                    },
                ],
            },
            patch_command_context(events, proposed_by_node_id="planner", actor_role="planner"),
            FakeClock(),
            SequentialIdGenerator(),
        )
        assert not any(item.event_type == "node_created" for item in output)
        assert any("owner" in str(item.payload.get("reason")) for item in output), output


@pytest.mark.graph_qualification
@pytest.mark.parametrize("worker_first", [True, False])
def test_same_patch_companions_inherit_explicit_owner_in_either_order(worker_first: bool) -> None:
    events = [event("node_created", {"node_id": "planner", "kind": "planner", "step_id": "parent"})]
    worker = {
        "op": "create_node",
        "node": {
            "node_id": "worker",
            "kind": "worker",
            "role": "builder",
            "task_region_id": "region",
            "step_id": "explicit/step",
            "task_id": "explicit/task",
            "objective": "Implement",
            "access_mode": "write",
            "effect_contract": "effectful_write",
            "acceptance": ["Done"],
        },
    }
    verifier = {
        "op": "create_node",
        "node": {
            "node_id": "verifier",
            "kind": "verifier",
            "role": "verifier",
            "task_region_id": "region",
        },
    }
    output = apply_command(
        build_projection(events),
        events,
        "submit_patch",
        {
            "patch_id": "companions",
            "base_graph_position": 0,
            "ops": [worker, verifier] if worker_first else [verifier, worker],
        },
        patch_command_context(events, proposed_by_node_id="planner", actor_role="planner"),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert output[0].event_type == "graph_patch_accepted", str(output[0].payload)
    assert {
        (item.payload["step_id"], item.payload["task_id"])
        for item in output
        if item.event_type == "node_created"
    } == {("explicit/step", "explicit/task")}


@pytest.mark.graph_qualification
@pytest.mark.parametrize("existing_region", [True, False])
@pytest.mark.parametrize("malformed_owner", [12, ["step"]])
def test_malformed_explicit_dynamic_owners_are_rejected(
    existing_region: bool, malformed_owner: object
) -> None:
    events = [event("node_created", {"node_id": "planner", "kind": "planner"})]
    if existing_region:
        events.append(
            event(
                "node_created",
                {
                    "node_id": "existing",
                    "kind": "verifier",
                    "role": "verifier",
                    "task_region_id": "region",
                    "step_id": "step",
                    "task_id": "task",
                },
                position=1,
            )
        )
    output = apply_command(
        build_projection(events),
        events,
        "submit_patch",
        {
            "patch_id": "invalid-owner",
            "base_graph_position": len(events) - 1,
            "ops": [
                {
                    "op": "create_node",
                    "node": {
                        "node_id": "verifier",
                        "kind": "verifier",
                        "role": "verifier",
                        "task_region_id": "region",
                        "step_id": malformed_owner,
                        "task_id": "task",
                    },
                }
            ],
        },
        patch_command_context(events, proposed_by_node_id="planner", actor_role="planner"),
        FakeClock(),
        SequentialIdGenerator(),
    )
    assert output[0].event_type == "graph_patch_rejected", str(output[0].payload)
    assert not any(item.event_type == "node_created" for item in output)
