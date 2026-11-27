"""Trusted per-batch command obligations survive compilation and govern declared checks."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.api import CreateRunRequest
from orchestrator.graph import (
    EventEnvelope,
    FakeClock,
    SequentialIdGenerator,
    build_projection,
    compile_batch_decision,
    compile_correction_decision,
    compile_reliable_plan_region_ops,
    projection_to_checkpoint,
    required_batch_commands_view,
    routine_snapshot_dynamic_feature_view,
    resolve_implementation_plan_context,
)
from orchestrator.db import create_engine, create_session_factory, init_db
from orchestrator.graph_runtime import GraphController, GraphEventStore
from tests.unit.test_gap_correction_decision import _correction_projection
from tests.unit.test_initial_planning_decision import (
    _discovery_context,
    _initial_context,
    _valid_implementation_plan,
)
from tests.unit.test_graph_decisions import decision_successor_events
from tests.unit.test_plan_stage_contract import _context, _replacement
from tests.unit.test_rejected_plan_correction_decision import _rejected_amendment_events
from tests.unit.test_successor_amendment_decision import _amendment_answer, _two_batch_events


pytestmark = pytest.mark.graph_qualification
_REQUIRED = "/usr/bin/trusted-check --batch parser"


@pytest.mark.parametrize("field", ["required_batch_commands", "evaluation_batch_commands"])
def test_trusted_batch_commands_survive_as_generic_frozen_snapshot_policy(field: str) -> None:
    raw = {field: {"parser": _REQUIRED}}
    original = deepcopy(raw)
    request = CreateRunRequest(
        routine_id="dynamic-graph-feature", repo_name="repo", branch="main", config=raw
    )
    assert request.config == original
    context = _initial_context(extra_run_config=raw)
    dynamic = routine_snapshot_dynamic_feature_view(context.graph_projection)
    assert dynamic is not None
    assert dynamic["required_batch_commands"] == {"parser": _REQUIRED}
    assert "evaluation_batch_commands" not in dynamic
    assert raw == original


@pytest.mark.parametrize(
    "config",
    [
        {"required_batch_commands": "a command"},
        {"evaluation_batch_commands": ["a command"]},
        {"required_batch_commands": {"../escape": _REQUIRED}},
        {"required_batch_commands": {"parser": "   "}},
        {"required_batch_commands": {"parser": {"argv": ["wrong shape"]}}},
        {"required_batch_commands": {"parser": "bad\x00command"}},
        {
            "required_batch_commands": {"parser": _REQUIRED},
            "evaluation_batch_commands": {"parser": "other"},
        },
    ],
)
def test_create_request_rejects_malformed_or_conflicting_trusted_command_maps(
    config: dict[str, Any],
) -> None:
    with pytest.raises(ValueError):
        CreateRunRequest(
            routine_id="dynamic-graph-feature", repo_name="repo", branch="main", config=config
        )


@pytest.mark.parametrize(
    "mode",
    ["prose_only", "broad_binding", "echo_wrapper", "argv_display_collision", "argv_precedence"],
)
def test_initial_plan_requires_actual_exact_governed_batch_check(mode: str) -> None:
    context = _discovery_context(
        extra_run_config={
            "evaluation_batch_commands": {"parser": _REQUIRED},
            "hidden_oracle_command": "/usr/bin/trusted-check",
        }
    )
    plan = _valid_implementation_plan()
    batch = plan["batches"][0]
    batch["acceptance"].append(f"Run exactly {_REQUIRED}.")
    if mode == "broad_binding":
        batch["checks"] = [
            {"name": "broad binding", "command_binding": "dynamic_feature_hidden_oracle"}
        ]
    elif mode == "echo_wrapper":
        batch["checks"] = [
            {"name": "quoted required command", "command_definition": {"cmd": f"echo {_REQUIRED}"}}
        ]
    elif mode == "argv_display_collision":
        batch["checks"] = [
            {"name": "same display text", "command_definition": {"argv": [_REQUIRED]}}
        ]
    elif mode == "argv_precedence":
        batch["checks"] = [
            {
                "name": "argv wins",
                "command_definition": {"argv": ["echo", _REQUIRED], "cmd": _REQUIRED},
            }
        ]
    with pytest.raises(ValueError, match="required.*check|check.*required"):
        resolve_implementation_plan_context(
            context.graph_projection, context.node_id
        ).validate_answer(plan)


@pytest.mark.parametrize("definition", [{"cmd": _REQUIRED}, {"command": _REQUIRED}])
def test_exact_required_invocation_is_declared_as_executable_check(
    definition: dict[str, Any],
) -> None:
    context = _discovery_context(
        extra_run_config={"required_batch_commands": {"parser": _REQUIRED}}
    )
    plan = _valid_implementation_plan()
    plan["batches"][0]["checks"].append(
        {"name": "required batch check", "command_definition": definition}
    )
    assert resolve_implementation_plan_context(
        context.graph_projection, context.node_id
    ).validate_answer(plan)


def test_future_catalog_entries_are_not_an_exhaustive_initial_batch_set() -> None:
    context = _discovery_context(
        extra_run_config={"required_batch_commands": {"future": "/check future"}}
    )
    assert resolve_implementation_plan_context(
        context.graph_projection, context.node_id
    ).validate_answer(_valid_implementation_plan())


def test_ordinary_plan_without_required_command_policy_keeps_existing_command_choices() -> None:
    context = _discovery_context()
    assert resolve_implementation_plan_context(
        context.graph_projection, context.node_id
    ).validate_answer(_valid_implementation_plan())


def test_policy_reader_is_frozen_at_compilation_and_does_not_backfill_old_snapshots() -> None:
    raw = {"required_batch_commands": {"parser": _REQUIRED}}
    context = _initial_context(extra_run_config=raw)
    raw["required_batch_commands"]["parser"] = "different live config"
    assert dict(required_batch_commands_view(context.graph_projection).object_items()) == {
        "parser": _REQUIRED
    }
    assert not required_batch_commands_view(_initial_context().graph_projection)


def test_matching_resolved_binding_qualifies_as_required_executable_invocation() -> None:
    context = _discovery_context(
        extra_run_config={
            "required_batch_commands": {"parser": _REQUIRED},
            "hidden_oracle_command": _REQUIRED,
        }
    )
    plan = _valid_implementation_plan()
    plan["batches"][0]["checks"] = [
        {"name": "exact supplied binding", "command_binding": "dynamic_feature_hidden_oracle"}
    ]
    assert resolve_implementation_plan_context(
        context.graph_projection, context.node_id
    ).validate_answer(plan)


def test_retained_real_plan_prose_and_broad_binding_do_not_schedule_exact_batch_check() -> None:
    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/graph/correction_scope_2f128f26.json").read_text()
    )
    context = _discovery_context(
        extra_run_config={
            "evaluation_batch_commands": fixture["required_batch_commands"],
            "hidden_oracle_command": fixture["hidden_oracle_command"],
        }
    )
    resolved = resolve_implementation_plan_context(context.graph_projection, context.node_id)
    original = deepcopy(fixture["accepted_plan"])
    with pytest.raises(ValueError, match="required.*check|check.*required"):
        resolved.validate_answer(original)
    assert original == fixture["accepted_plan"]
    repaired = deepcopy(original)
    repaired["batches"][0]["checks"].append(
        {
            "name": "exact declared required check",
            "command_definition": {"cmd": fixture["required_batch_commands"]["single"]},
        }
    )
    assert resolved.validate_answer(repaired)


def _policy_events(events: list[Any], commands: dict[str, str]) -> list[Any]:
    events = deepcopy(events)
    for index, event in enumerate(events):
        if event.payload.get("record_id") != "routine-snapshot-record":
            continue
        payload = deepcopy(event.payload)
        payload["value"]["dynamic_feature"]["required_batch_commands"] = commands
        events[index] = event.model_copy(update={"payload": payload})
    return events


def test_successor_proceed_refuses_missing_governed_later_batch_check_before_effects() -> None:
    projection = build_projection(_policy_events(_two_batch_events(), {"api": _REQUIRED}))
    before = projection_to_checkpoint(projection, position=999)
    with pytest.raises(ValueError, match="required.*check|check.*required"):
        compile_batch_decision(
            projection,
            node_id="planner-plan",
            decision_request_id="required-proceed",
            base_graph_position=999,
            answer={"disposition": "proceed", "implementation_notes": ""},
        )
    assert projection_to_checkpoint(projection, position=999) == before


@pytest.mark.parametrize("exact", [False, True])
def test_successor_amendment_must_establish_required_executable_check(exact: bool) -> None:
    projection = build_projection(_policy_events(_two_batch_events(), {"api": _REQUIRED}))
    answer = _amendment_answer()
    if exact:
        answer["amendment"]["refinements"][0]["checks"].append(
            {"name": "required check", "command_definition": {"cmd": _REQUIRED}}
        )
        compiled = compile_batch_decision(
            projection,
            node_id="planner-plan",
            decision_request_id="required-amendment",
            base_graph_position=999,
            answer=answer,
        )
        assert compiled.semantic_records and not any(
            op.get("node", {}).get("access_mode") == "write" for op in compiled.ops
        )
    else:
        with pytest.raises(ValueError, match="required.*check|check.*required"):
            compile_batch_decision(
                projection,
                node_id="planner-plan",
                decision_request_id="required-amendment",
                base_graph_position=999,
                answer=answer,
            )


def test_actual_final_horizon_checks_cannot_replace_required_invocation_with_wrapper() -> None:
    projection = build_projection(_policy_events(decision_successor_events(), {"core": _REQUIRED}))
    with pytest.raises(ValueError, match="required.*check|check.*required"):
        compile_reliable_plan_region_ops(
            {
                "operation_key": "required-final-horizon",
                "scope": "core",
                "objective": "Build core.",
                "requirement_ids": ["REQ-1"],
                "dependencies": [],
                "acceptance": ["Core works."],
                "rubric": ["Core works."],
                "checks": [
                    {"name": "wrapped command", "command_definition": {"cmd": f"echo {_REQUIRED}"}}
                ],
            },
            projection=projection,
            proposed_by_node_id="planner-plan",
            patch_id="required-final-patch",
            trusted_plan_record_id="accepted-decision-plan",
            trusted_plan_verification_record_id="plan-passed",
            trusted_requirement_record_ids=("requirement-record-1",),
        )


def test_corrective_work_cannot_repeat_batch_without_its_required_check() -> None:
    projection = _correction_projection(required_batch_commands={"core": _REQUIRED})
    with pytest.raises(ValueError, match="required.*check|check.*required"):
        compile_correction_decision(
            projection,
            node_id="planner-plan",
            decision_request_id="required-corrective",
            base_graph_position=999,
            answer={
                "disposition": "corrective_work",
                "diagnosis": "Batch failed.",
                "remedy": "Repair it.",
                "scope_items_to_repair": ["s1"],
                "evidence": ["e1"],
            },
        )


def test_rejected_amendment_correction_preserves_required_command_policy() -> None:
    events, node_id, _rejected_id = _rejected_amendment_events()
    projection = build_projection(_policy_events(events, {"api": _REQUIRED}))
    with pytest.raises(ValueError, match="required.*check|check.*required"):
        compile_correction_decision(
            projection,
            node_id=node_id,
            decision_request_id="required-rejected-amendment",
            base_graph_position=999,
            answer={
                "disposition": "plan_revision",
                "reason": "Clarify the rejected proposal.",
                "amendment": {
                    "refinements": [{"batch": "api", "review_points": ["Review exact command."]}]
                },
            },
        )


async def test_initial_replacement_cannot_drop_required_executable_check(tmp_path: Path) -> None:
    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/graph/plan_stage_99201db3.json").read_text()
    )
    events = _policy_events(
        [EventEnvelope.model_validate(item) for item in fixture["events"]], {"single": _REQUIRED}
    )
    engine = create_engine(tmp_path / "required-initial-replacement.db")
    await init_db(engine)
    sessions = create_session_factory(engine)
    try:
        async with sessions() as session:
            await GraphEventStore(session).append_events(fixture["source_run_id"], 0, events)
            await session.commit()
        projection = await GraphController(
            sessions, FakeClock(), SequentialIdGenerator(), auto_dispatch=False
        ).read_projection(fixture["source_run_id"])
        context = _context(projection, correction=True)
        with pytest.raises(ValueError, match="required.*check|check.*required"):
            compile_correction_decision(
                projection,
                node_id=context.node_id,
                decision_request_id="required-initial-replacement",
                base_graph_position=context.graph_events[-1].position,
                answer=_replacement(context),
            )
    finally:
        await engine.dispose()
