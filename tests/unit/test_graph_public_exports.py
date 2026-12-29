"""Keep the graph package's explicit public surface complete and exact."""

import ast
from dataclasses import fields
from functools import cache
from importlib import import_module
import inspect
from pathlib import Path

from orchestrator.graph import (
    COMMAND_SPECS,
    CommandInvocation,
    ProjectionCheckpointCodecError,
    ProjectionIntegrityDiagnostic,
    accepted_output_records_by_node_port_view,
    node_states_view,
    run_state,
    task_states_view,
    validate_projection_critical_invariants,
)


_ROOT = Path(__file__).parents[2]
_GRAPH_INIT = _ROOT / "src/orchestrator/graph/__init__.py"


def _is_type_checking_guard(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "TYPE_CHECKING"
        and not node.orelse
    )


def _lazy_graph_api() -> set[str]:
    """Names declared only for type checkers and served by module ``__getattr__``."""
    names: set[str] = set()
    for node in ast.parse(_GRAPH_INIT.read_text()).body:
        if not isinstance(node, ast.If) or not _is_type_checking_guard(node):
            continue
        for statement in node.body:
            assert isinstance(statement, ast.ImportFrom), ast.dump(statement)
            names.update(alias.asname or alias.name for alias in statement.names)
    return names


def _declared_graph_api() -> set[str]:
    names: set[str] = set(_lazy_graph_api())
    for node in ast.parse(_GRAPH_INIT.read_text()).body:
        if isinstance(node, ast.ImportFrom) and node.module == "typing":
            # Typing helpers such as TYPE_CHECKING support the module itself;
            # they are not part of the graph API.
            continue
        if isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return {name for name in names if not name.startswith("_")}


@cache
def _public_graph_consumers() -> frozenset[str]:
    consumers: set[str] = set()
    for source_root in (_ROOT / "src", _ROOT / "scripts"):
        for path in source_root.rglob("*.py"):
            if path == _GRAPH_INIT:
                continue
            consumers.update(_graph_consumers(path.read_text()))
    return frozenset(consumers)


def _graph_consumers(source: str) -> set[str]:
    nodes = list(ast.walk(ast.parse(source)))
    graph_aliases: set[str] = set()
    uses_qualified_graph = False
    consumers: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name != "orchestrator.graph":
                    continue
                if alias.asname is None:
                    uses_qualified_graph = True
                else:
                    graph_aliases.add(alias.asname)
        elif isinstance(node, ast.ImportFrom) and node.module == "orchestrator":
            graph_aliases.update(
                alias.asname or alias.name for alias in node.names if alias.name == "graph"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "orchestrator.graph":
            consumers.update(alias.name for alias in node.names)
    for node in nodes:
        if not isinstance(node, ast.Attribute):
            continue
        if isinstance(node.value, ast.Name) and node.value.id in graph_aliases:
            consumers.add(node.attr)
        elif (
            uses_qualified_graph
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "orchestrator"
            and node.value.attr == "graph"
        ):
            consumers.add(node.attr)
    return consumers


def test_graph_public_exports_are_exact_and_cover_application_consumers() -> None:
    graph = import_module("orchestrator.graph")

    assert _declared_graph_api() == set(graph.__all__)
    assert _public_graph_consumers() <= _declared_graph_api()
    assert len(graph.__all__) == len(set(graph.__all__))
    assert all(hasattr(graph, name) for name in graph.__all__)


def test_type_checking_only_exports_resolve_lazily_at_runtime() -> None:
    graph = import_module("orchestrator.graph")
    scenario = import_module("orchestrator.graph.scenario")

    assert _lazy_graph_api() == {"run_scenario"}
    assert "TYPE_CHECKING" not in graph.__all__
    assert graph.run_scenario is scenario.run_scenario


def test_graph_public_consumer_inventory_excludes_test_only_imports() -> None:
    assert "ProjectionIntegrityDiagnostic" not in _public_graph_consumers()


def test_graph_public_consumer_inventory_handles_module_import_forms() -> None:
    source = """
import orchestrator.graph
import orchestrator.graph as graph_alias
from orchestrator import graph as package_graph

orchestrator.graph.run_state(projection)
graph_alias.task_states_view(projection)
package_graph.node_states_view(projection)
"""

    assert _graph_consumers(source) == {"node_states_view", "run_state", "task_states_view"}


def test_disposable_checkpoint_integrity_api_is_public() -> None:
    assert not issubclass(ProjectionCheckpointCodecError, ValueError)
    assert ProjectionIntegrityDiagnostic(path="projection", reason="invalid").path == "projection"
    assert callable(validate_projection_critical_invariants)


def test_projection_queries_are_available_only_from_the_graph_public_api() -> None:
    graph = import_module("orchestrator.graph")

    assert {
        "accepted_output_records_by_node_port_view",
        "node_states_view",
        "run_state",
        "task_states_view",
    } <= set(graph.__all__)
    assert (
        graph.accepted_output_records_by_node_port_view is accepted_output_records_by_node_port_view
    )
    assert graph.node_states_view is node_states_view
    assert graph.run_state is run_state
    assert graph.task_states_view is task_states_view


def test_command_primitives_have_lower_level_owners_and_compatibility_exports() -> None:
    graph = import_module("orchestrator.graph")
    command_types = import_module("orchestrator.graph.command_types")
    event_emission = import_module("orchestrator.graph.event_emission")
    commands = import_module("orchestrator.graph.commands")

    assert graph.Clock is command_types.Clock
    assert graph.IdGenerator is command_types.IdGenerator
    assert graph.event_factory is event_emission.event_factory
    assert graph.serialize_event_payload is event_emission.serialize_event_payload
    assert commands.event_factory is event_emission.event_factory
    assert commands.serialize_event_payload is event_emission.serialize_event_payload


def test_command_registry_uses_one_input_only_invocation_protocol() -> None:
    assert {field.name for field in fields(CommandInvocation)} == {
        "projection",
        "events",
        "command_type",
        "context",
        "make_event",
        "clock",
        "id_gen",
    }
    assert all(
        tuple(inspect.signature(spec.handler).parameters) == ("invocation", "payload")
        for spec in COMMAND_SPECS.values()
    )


def test_command_primitive_modules_do_not_depend_on_dispatch_or_handlers() -> None:
    for module_name in ("command_types", "event_emission"):
        module_path = _ROOT / "src" / "orchestrator" / "graph" / f"{module_name}.py"
        source = module_path.read_text()
        assert "orchestrator.graph.commands" not in source
        assert "orchestrator.graph._commands" not in source
