from __future__ import annotations

from orchestrator.config import resolve_execution_mode


def test_execution_mode_precedence_is_shared_and_typed() -> None:
    assert resolve_execution_mode("legacy", "graph", "graph") == "legacy"
    assert resolve_execution_mode(None, "legacy", "graph") == "legacy"
    assert resolve_execution_mode(None, None, "graph") == "graph"
