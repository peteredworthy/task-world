from __future__ import annotations

import pytest
from pydantic import ValidationError

from orchestrator.graph_runtime import GraphExecutionBudget


def test_graph_execution_budget_accepts_only_bounded_integer_limits() -> None:
    budget = GraphExecutionBudget.model_validate({"max_runner_starts": 16})

    assert budget.max_runner_starts == 16


def test_complete_evaluation_budget_preserves_all_approved_limits() -> None:
    payload = {
        "max_runner_starts": 16,
        "max_rejected_answers": 32,
        "max_execution_rejected_answers": 2,
        "max_execution_wall_seconds": 180,
        "max_run_wall_seconds": 2880,
        "max_executions_per_node": 1,
    }
    budget = GraphExecutionBudget.model_validate(payload)
    assert budget.model_dump(exclude_none=True) == payload


@pytest.mark.parametrize(
    "field,ceiling",
    [
        ("max_rejected_answers", 32),
        ("max_execution_rejected_answers", 2),
        ("max_execution_wall_seconds", 180),
        ("max_run_wall_seconds", 2880),
        ("max_executions_per_node", 1),
    ],
)
@pytest.mark.parametrize("invalid", [True, "1", 0, -1, None])
def test_evaluation_limits_reject_non_integer_or_out_of_range_values(
    field: str,
    ceiling: int,
    invalid: object,
) -> None:
    if invalid is None:
        invalid = ceiling + 1
    with pytest.raises(ValidationError):
        GraphExecutionBudget.model_validate({"max_runner_starts": 16, field: invalid})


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
