from __future__ import annotations

import pytest
from pydantic import ValidationError

from orchestrator.graph_runtime import GraphExecutionBudget


def test_graph_execution_budget_accepts_only_bounded_integer_limits() -> None:
    budget = GraphExecutionBudget.model_validate({"max_runner_starts": 16})

    assert budget.max_runner_starts == 16


@pytest.mark.parametrize(
    "payload",
    [
        {"max_runner_starts": 17},
        {"max_runner_starts": True},
        {"max_runner_starts": 16, "unreviewed": True},
    ],
)
def test_graph_execution_budget_rejects_unsafe_or_untyped_limits(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        GraphExecutionBudget.model_validate(payload)
