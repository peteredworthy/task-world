"""Tests for Codex Server phase filtering, step tools, and MCP wiring."""

import logging

from orchestrator.runners import build_dynamic_tool_specs
from orchestrator.runners.types import ExecutionContext


async def _clarify(_question: str) -> str:
    return "pending"


def _make_context(**overrides) -> ExecutionContext:
    defaults: dict[str, object] = dict(
        run_id="r1",
        task_id="t1",
        working_dir="/tmp",
        prompt="test",
        requirements=["R1"],
        available_tools=None,
        mcp_servers=None,
        clarification_callback=None,
    )
    defaults.update(overrides)
    return ExecutionContext(**defaults)


class TestCodexPhaseFiltering:
    def test_builder_no_grade(self):
        specs = build_dynamic_tool_specs(is_verifier=False)
        names = {s["name"] for s in specs}
        assert "grade" not in names
        assert "set_grade" not in names

    def test_verifier_has_grade(self):
        specs = build_dynamic_tool_specs(is_verifier=True)
        names = {s["name"] for s in specs}
        # grade or set_grade should be present
        assert "grade" in names or "set_grade" in names

    def test_builder_has_builder_workflow_tools(self):
        specs = build_dynamic_tool_specs(is_verifier=False)
        names = {s["name"] for s in specs}

        assert names == {"update_checklist", "submit", "request_clarification"}

    def test_verifier_has_verifier_workflow_tools(self):
        specs = build_dynamic_tool_specs(is_verifier=True)
        names = {s["name"] for s in specs}

        assert names == {"grade", "submit"}

    def test_planner_context_includes_submit_graph_patch(self):
        specs = build_dynamic_tool_specs(
            is_verifier=False,
            context=_make_context(node_kind="planner", node_role="planner"),
        )
        names = {s["name"] for s in specs}
        assert {
            "create_work_region",
            "attach_verifier",
            "attach_check",
            "create_gap_planner",
            "create_join",
            "request_gate",
            "retire_or_supersede",
            "submit_graph_patch",
        }.issubset(names)
        assert "submit_graph_patch" in names

    def test_gap_planner_context_includes_gap_macros(self):
        specs = build_dynamic_tool_specs(
            is_verifier=False,
            context=_make_context(node_kind="planner", node_role="gap_planner"),
        )
        names = {s["name"] for s in specs}
        assert {
            "create_corrective_region",
            "attach_verifier",
            "attach_check",
            "request_gate",
            "submit_graph_patch",
        }.issubset(names)
        assert "create_work_region" not in names
        assert "create_join" not in names
        assert "retire_or_supersede" not in names

    def test_registered_gap_planner_kind_uses_contract_tools(self):
        specs = build_dynamic_tool_specs(
            is_verifier=False,
            context=_make_context(node_kind="gap_planner"),
        )
        names = {s["name"] for s in specs}
        assert {
            "create_corrective_region",
            "attach_verifier",
            "attach_check",
            "request_gate",
            "submit_graph_patch",
        }.issubset(names)
        assert "create_work_region" not in names
        assert "create_join" not in names
        assert "retire_or_supersede" not in names

    def test_special_planner_roles_do_not_inherit_graph_mutation_tools(self):
        for role in ("fan_out_reader", "fan_out_join"):
            specs = build_dynamic_tool_specs(
                is_verifier=False,
                context=_make_context(node_kind="planner", node_role=role),
            )
            names = {s["name"] for s in specs}
            assert "submit_graph_patch" not in names
            assert names == {"update_checklist", "submit"}

    def test_clarification_requires_registered_callback(self):
        unsupported = _make_context(
            node_kind="planner",
            node_role="fan_out_reader",
            available_tools=None,
        )
        supported = _make_context(
            node_kind="worker",
            node_role="builder",
            available_tools=["request_clarification"],
            clarification_callback=_clarify,
        )

        unsupported_names = {spec["name"] for spec in build_dynamic_tool_specs(context=unsupported)}
        supported_names = {spec["name"] for spec in build_dynamic_tool_specs(context=supported)}

        assert "request_clarification" not in unsupported_names
        assert "request_clarification" in supported_names

    def test_non_planner_context_excludes_submit_graph_patch(self):
        specs = build_dynamic_tool_specs(
            is_verifier=False,
            context=_make_context(node_kind="worker", node_role="builder"),
        )
        names = {s["name"] for s in specs}
        assert "submit_graph_patch" not in names


class TestCodexStepTools:
    def test_unknown_tool_warning(self, caplog):
        ctx = _make_context(available_tools=["nonexistent"])
        with caplog.at_level(logging.WARNING):
            build_dynamic_tool_specs(is_verifier=False, context=ctx)
        assert "nonexistent" in caplog.text

    def test_no_context_backward_compat(self):
        specs = build_dynamic_tool_specs(is_verifier=False)
        assert len(specs) > 0  # Returns standard tools
