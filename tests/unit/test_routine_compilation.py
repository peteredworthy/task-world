"""Routine files and inline routines compiled to graph events, without a database."""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.config import (
    CodingProgram,
    ProgramCommand,
    RoutineConfig,
    load_routine_from_path,
)
from orchestrator.graph import (
    EventEnvelope,
    FakeClock,
    GraphProjection,
    SequentialIdGenerator,
    build_projection,
    cache_authority_binding,
    compile_routine,
    input_bindings_view,
    node_kinds_view,
)
from tests.unit.graph_test_utils import node_created_event

# Active routines and the examples, not archived fragments.
ROUTINE_PATHS = [
    Path("routines/demo-task.yaml"),
    *sorted(Path("routines").glob("*/routine.yaml")),
    *sorted(Path("examples/routines").glob("*.yaml")),
]

DYNAMIC_FEATURE_ROUTINE_PATH = Path("routines/dynamic-graph-feature/routine.yaml")


@pytest.mark.parametrize("routine_path", ROUTINE_PATHS, ids=str)
def test_active_and_example_routines_load_and_compile_cleanly(routine_path: Path) -> None:
    routine = load_routine_from_path(routine_path)
    events = compile_routine(
        routine,
        FakeClock(),
        SequentialIdGenerator(),
        run_id=f"corpus-{routine.id}",
        run_config=_approved_run_config(routine),
    )
    projection = build_projection(events)

    assert len(node_kinds_view(projection)) >= 3
    if routine.graph is not None:
        return  # A program declares nodes, not steps and tasks.
    assert _count_nodes(projection, "worker") == _task_count(routine)
    assert _count_nodes(projection, "verifier") == _verifier_count(routine)
    assert _count_nodes(projection, "check") == _check_count(routine)
    assert _count_nodes(projection, "gate") == _gate_count(routine)


def test_dynamic_graph_feature_routine_loads_with_graph_head_config() -> None:
    routine = load_routine_from_path(DYNAMIC_FEATURE_ROUTINE_PATH)

    assert routine.id == "dynamic-graph-feature"
    assert routine.planner_generation_budget == 10
    assert routine.file_state_policy is not None
    assert routine.file_state_policy.scan_budget.max_entries == 50_000
    assert routine.file_state_policy.scan_budget.max_bytes == 1_073_741_824
    assert routine.steps
    first_step = routine.steps[0]
    assert first_step.kind == "planner"
    assert first_step.tasks == []
    assert first_step.step_context is not None
    assert "construct_reliable_plan_region" in first_step.step_context
    assert first_step.available_tools == ["submit_graph_patch", "construct_reliable_plan_region"]
    inputs = {input_def.name: input_def for input_def in routine.inputs}
    assert "feature_spec_path" in inputs
    assert "feature_spec_content" in inputs
    assert "acceptance_command" in inputs
    assert inputs["feature_spec_path"].required is True
    assert inputs["feature_spec_content"].required is False
    assert inputs["feature_spec_content"].default == ""
    assert inputs["acceptance_command"].required is True
    assert inputs["acceptance_command_timeout_seconds"].required is False
    assert inputs["acceptance_command_timeout_seconds"].default == 180.0
    assert inputs["hidden_oracle_command"].required is False
    assert inputs["hidden_oracle_command"].default == ""
    assert inputs["patch_budget"].required is False
    assert inputs["patch_budget"].default == 8
    assert inputs["gap_policy_profile"].required is False
    assert inputs["gap_policy_profile"].default == "standard"


def test_worker_payload_carries_required_routine_checks_into_submission_gate() -> None:
    routine = RoutineConfig.model_validate(
        {
            "id": "submission-gate-commands",
            "name": "Submission gate commands",
            "steps": [
                {
                    "id": "step-1",
                    "title": "Step 1",
                    "tasks": [
                        {
                            "id": "task-1",
                            "title": "Task 1",
                            "accepted_baseline_failure_fingerprints": ["a" * 64],
                            "acceptance_command_timeout_seconds": 725,
                            "auto_verify": {
                                "items": [
                                    {"id": "required", "cmd": "uv run pytest -q"},
                                    {
                                        "id": "advisory",
                                        "cmd": "uv run ruff check .",
                                        "must": False,
                                    },
                                ]
                            },
                            "fan_out": {
                                "input_glob": "plans/*.md",
                                "output_pattern": "results/{stem}.md",
                                "per_item_prompt": "Implement {input}",
                                "auto_verify": {
                                    "items": [
                                        {"id": "duplicate", "cmd": "uv run pytest -q"},
                                        {"id": "types", "cmd": "uv run pyright"},
                                    ]
                                },
                            },
                        }
                    ],
                }
            ],
        }
    )

    events = compile_routine(
        routine,
        FakeClock(),
        SequentialIdGenerator(),
        run_id="submission-gate-commands-run",
    )
    worker = next(
        event
        for event in events
        if event.event_type == "node_created" and event.payload.get("kind") == "worker"
    )

    assert worker.payload["acceptance_commands"] == [
        "uv run pytest -q",
        "uv run pyright",
    ]
    assert worker.payload["accepted_baseline_failure_fingerprints"] == ["a" * 64]
    assert worker.payload["acceptance_command_timeout_seconds"] == 725
    assert worker.payload["effect_contract"] == "effectful_write"
    assert worker.payload["access_mode"] == "write"


def test_compile_resolves_run_inputs_across_routine_authored_graph_fields() -> None:
    routine = RoutineConfig.model_validate(
        {
            "id": "templated-graph-fields",
            "name": "Templated graph fields",
            "steps": [
                {
                    "id": "plan",
                    "kind": "planner",
                    "title": "Plan {{feature}}",
                    "step_context": "Plan {{request}} while retaining {{runtime_value}}.",
                },
                {
                    "id": "build",
                    "title": "Build {{feature}}",
                    "step_context": "Step context for {{feature}}",
                    "tasks": [
                        {
                            "id": "write",
                            "title": "Write {{feature}}",
                            "task_context": "Request: {{request}}; later: {{runtime_value}}",
                            "requirements": [
                                {"id": "R1", "desc": "Create docs/{{feature}}/intent.md"}
                            ],
                            "artifacts": [{"path": "docs/{{feature}}/intent.md"}],
                            "implementation_paths": ["src/{{feature}}"],
                            "context_from": [
                                {
                                    "artifact": "docs/{{feature}}/source.md",
                                    "as": "source_{{feature}}",
                                    "critical": "Preserve {{request}}",
                                }
                            ],
                            "auto_verify": {
                                "items": [
                                    {
                                        "id": "intent",
                                        "cmd": "test -f docs/{{feature}}/intent.md",
                                    }
                                ]
                            },
                            "verifier": {
                                "rubric": [
                                    {"id": "R1", "text": "Verify {{request}} for {{feature}}"}
                                ]
                            },
                        },
                        {
                            "id": "fanout",
                            "title": "Fan out {{feature}}",
                            "fan_out": {
                                "input_glob": "docs/{{feature}}/*.md",
                                "output_pattern": "docs/{{feature}}/{{item_stem}}.out",
                                "per_item_prompt": (
                                    "Apply {{request}} to {{item_content}} at {{output_path}}"
                                ),
                                "shared_context": [
                                    "{{file:docs/{{feature}}/shared.md}}",
                                    "{{runtime_value}}",
                                ],
                                "auto_verify": {
                                    "items": [
                                        {"id": "fanout-output", "cmd": "test -f {{output_path}}"}
                                    ]
                                },
                            },
                        },
                    ],
                },
            ],
        }
    )

    events = compile_routine(
        routine,
        FakeClock(),
        SequentialIdGenerator(),
        run_id="templated-graph-fields-run",
        run_config={"feature": "share-task-detail-ui", "request": "Share task detail UI"},
    )

    planner = node_created_event(events, "planner-plan").payload
    worker = node_created_event(events, "worker-build-write").payload
    verifier = node_created_event(events, "verifier-build-write").payload
    fanout_reader = node_created_event(events, "fanout-reader-build-fanout").payload
    fanout_worker = node_created_event(events, "worker-build-fanout").payload
    requirement = _accepted_record(events, "requirement-build-write-r1").payload
    context_artifact = _accepted_record(events, "artifact-reference-build-write-0").payload

    assert planner["title"] == "Plan share-task-detail-ui"
    assert planner["step_context"] == (
        "Plan Share task detail UI while retaining {{runtime_value}}."
    )
    assert worker["title"] == "Write share-task-detail-ui"
    assert worker["task_context"] == ("Request: Share task detail UI; later: {{runtime_value}}")
    assert worker["artifacts"] == [
        {"path": "docs/share-task-detail-ui/intent.md", "required": True, "track_resolution": False}
    ]
    assert worker["authority"]["resource_claims"][0]["paths"] == [
        "docs/share-task-detail-ui/intent.md",
        "src/share-task-detail-ui",
    ]
    assert worker["acceptance_commands"] == [
        "test -f docs/share-task-detail-ui/intent.md",
        "test -f docs/share-task-detail-ui/source.md",
    ]
    assert verifier["rubric"][0]["text"] == ("Verify Share task detail UI for share-task-detail-ui")
    assert requirement["value"]["text"] == "Create docs/share-task-detail-ui/intent.md"
    assert context_artifact["value"]["uri"] == "docs/share-task-detail-ui/source.md"
    assert context_artifact["value"]["summary"] == "Preserve Share task detail UI"

    expected_fan_out = {
        "input_glob": "docs/share-task-detail-ui/*.md",
        "output_pattern": "docs/share-task-detail-ui/{{item_stem}}.out",
        "per_item_prompt": ("Apply Share task detail UI to {{item_content}} at {{output_path}}"),
        "shared_context": [
            "{{file:docs/share-task-detail-ui/shared.md}}",
            "{{runtime_value}}",
        ],
        "max_attempts": 4,
        "max_concurrent": 4,
        "max_turns": None,
        "auto_verify": {
            "items": [{"id": "fanout-output", "cmd": "test -f {{output_path}}", "must": True}],
            "tail_lines": 20,
        },
    }
    assert fanout_reader["fan_out"] == expected_fan_out
    assert fanout_worker["fan_out"] == expected_fan_out
    assert fanout_worker["acceptance_commands"] == ["test -f {{output_path}}"]


def test_dynamic_graph_feature_compiles_to_single_initial_planner_head() -> None:
    routine = load_routine_from_path(DYNAMIC_FEATURE_ROUTINE_PATH)
    events = compile_routine(
        routine,
        FakeClock(),
        SequentialIdGenerator(),
        run_id="dynamic-feature",
        source_path=str(DYNAMIC_FEATURE_ROUTINE_PATH),
    )
    projection = build_projection(events)

    authority = cache_authority_binding(projection)
    assert authority.policy.scan_budget.max_entries == 50_000
    assert authority.policy.scan_budget.max_bytes == 1_073_741_824

    assert node_kinds_view(projection)["root"] == "root"
    assert node_kinds_view(projection)["routine-snapshot"] == "artifact"
    planner_ids = [
        node_id
        for node_id, node_kind in node_kinds_view(projection).items()
        if node_kind == "planner"
    ]
    assert planner_ids == ["planner-s-01"]
    assert len(planner_ids) == 1
    assert _count_nodes(projection, "worker") == 0
    assert _count_nodes(projection, "verifier") == 0

    planner = node_created_event(events, planner_ids[0])
    assert planner.payload["generation_index"] == 0
    planner_authority = planner.payload["authority"]
    assert planner_authority["resource_claims"] == [{"mode": "graph_write", "scope": "graph"}]
    assert planner.payload["cache_authority_hash"] == authority.hash
    output_ports = {output["port"] for output in planner.payload["outputs"]}
    assert output_ports == {"graph_patch", "completion"}
    assert planner.payload["state"] == "planned"

    planner_input_binding = input_bindings_view(projection)[planner_ids[0]]["routine_snapshot"]
    assert planner_input_binding.record_ids == ["routine-snapshot-record"]
    snapshot_record = _accepted_record(events, "routine-snapshot-record")
    assert snapshot_record.payload["record_type"] == "routine_snapshot"
    assert snapshot_record.payload["producer_node_id"] == "routine-snapshot"
    assert snapshot_record.payload["value"]["cache_authority_hash"] == authority.hash
    assert snapshot_record.payload["value"]["cache_authority_preimage"] == authority.preimage

    root_node = node_created_event(events, "root")
    assert root_node.payload["planner_generation_budget"] == 10


def _approved_run_config(routine: RoutineConfig) -> dict[str, object]:
    """What a launch supplies: defaults, a specification and approved commands."""
    program = routine.graph
    if program is None:
        return {}
    if isinstance(program, CodingProgram):
        names = {*program.checks, *(check for work in program.work for check in work.checks)}
        names |= {program.integration_command} if program.integration_command else set()
    else:
        names = {node.binding for node in program.nodes.values() if node.binding}
    approved = {name: ProgramCommand(argv=["/usr/bin/true"]) for name in names}
    return {
        **{key: rule.default for key, rule in program.parameters.items()},
        "feature_spec_content": "Deliver one file.",
        "_program_commands": program.bind_commands(approved),
    }


def _task_count(routine: RoutineConfig) -> int:
    return sum(len(step.tasks) for step in routine.steps)


def _verifier_count(routine: RoutineConfig) -> int:
    return sum(1 for step in routine.steps for task in step.tasks if task.verifier.rubric)


def _check_count(routine: RoutineConfig) -> int:
    return sum(
        len(task.auto_verify.items)
        + (len(task.fan_out.auto_verify.items) if task.fan_out and task.fan_out.auto_verify else 0)
        for step in routine.steps
        for task in step.tasks
    )


def _gate_count(routine: RoutineConfig) -> int:
    return sum(1 for step in routine.steps if step.gate is not None)


def _count_nodes(projection: GraphProjection, kind: str) -> int:
    return sum(1 for node_kind in node_kinds_view(projection).values() if node_kind == kind)


def _accepted_record(events: list[EventEnvelope], record_id: str) -> EventEnvelope:
    for event in events:
        if (
            event.event_type == "output_record_accepted"
            and event.payload.get("record_id") == record_id
        ):
            return event
    raise AssertionError(f"missing output_record_accepted event for {record_id}")
