"""Shared child-order helper used by graph startup recovery."""

from types import SimpleNamespace
from typing import Any

from orchestrator.api.app import _topological_sort_children_first


def _stub_run(run_id: str, parent_run_id: str | None = None) -> Any:
    """Minimal stand-in for orchestrator.state.models.Run for sort tests."""
    return SimpleNamespace(id=run_id, parent_run_id=parent_run_id)


def test_topological_sort_children_first_orders_descendants_first() -> None:
    parent = _stub_run("p")
    child_a = _stub_run("a", parent_run_id="p")
    child_b = _stub_run("b", parent_run_id="p")
    grandchild = _stub_run("g", parent_run_id="a")

    ordered = _topological_sort_children_first([parent, child_a, child_b, grandchild])
    positions = {r.id: i for i, r in enumerate(ordered)}

    assert positions["g"] < positions["a"]
    assert positions["a"] < positions["p"]
    assert positions["b"] < positions["p"]


def test_topological_sort_children_first_handles_external_parent() -> None:
    """A child whose parent is not in the input set is treated as a root."""
    orphan_child = _stub_run("c", parent_run_id="external-parent-not-in-set")
    standalone = _stub_run("s")

    ordered = _topological_sort_children_first([orphan_child, standalone])

    assert {r.id for r in ordered} == {"c", "s"}


def test_topological_sort_children_first_preserves_empty_input() -> None:
    assert _topological_sort_children_first([]) == []
