"""Runner-facing rejection behavior for general submission coordination."""

from __future__ import annotations

from dataclasses import dataclass, field
import pytest

from orchestrator.graph import initial_projection
from orchestrator.graph_runtime import (
    DecisionAnswerBudgetExhaustedError,
    DecisionAnswerDeliveryConflictError,
    GraphDispatchContext,
)
from orchestrator.graph_runtime.general_submission import ExecutionSubmissionCoordinator
from orchestrator.runners import (
    SubmissionAcknowledgement,
    SubmissionRejectedError,
    submission_rejection_requires_stop,
)


class _Runtime:
    def submission_contract(self, _context: GraphDispatchContext) -> None:
        return None

    def requires_graph_patch_before_submit(self, _context: GraphDispatchContext) -> bool:
        return False


class _DecisionSubmission:
    async def submit(self, _context: GraphDispatchContext, _submission: object) -> None:
        raise AssertionError("ordinary worker submission must not use the decision orchestrator")


class _RejectedGeneralSubmission:
    def __init__(self, error: ValueError) -> None:
        self.error = error
        self.accepted_records = 0

    async def submit(
        self,
        _context: GraphDispatchContext,
        _grades: list[tuple[str, str, str | None]],
        _records: list[dict[str, object]] | None,
    ) -> None:
        raise self.error


@dataclass
class _State:
    grades: list[tuple[str, str, str | None]] = field(default_factory=list)
    submitted_callback: bool = False
    terminal_typed_submission_accepted: bool = False
    submission_acknowledgement: SubmissionAcknowledgement | None = None
    first_submission_rejection_category: str | None = None
    first_submission_rejection_detail: str | None = None
    submission_rejection_categories: set[str] = field(default_factory=set)
    latest_submission_rejection: SubmissionAcknowledgement | None = None
    decision_answer_budget_exhausted: bool = False
    graph_patch_submitted: bool = False
    graph_patch_accepted: bool = False
    graph_successor_accepted: bool = False
    graph_finalization_accepted: bool = False
    stopped: list[SubmissionAcknowledgement] = field(default_factory=list)

    async def stop_runner_after_noncorrectable_rejection(
        self, acknowledgement: SubmissionAcknowledgement
    ) -> None:
        if submission_rejection_requires_stop(acknowledgement):
            self.stopped.append(acknowledgement)


def _context() -> GraphDispatchContext:
    return GraphDispatchContext(
        run_id="run-1",
        node_id="worker-1",
        node_kind="worker",
        node_role="worker",
        node_payload={"node_id": "worker-1", "kind": "worker", "role": "worker"},
        requirements=[],
        worktree_path="/tmp/worktree",
        lease_id="lease-1",
        lease_generation=1,
        execution_id="execution-1",
        base_snapshot_id="snapshot-1",
        dispatch_event_id="dispatch-1",
        graph_projection=initial_projection(),
        graph_events=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "category", "next_action", "budget_exhausted"),
    [
        (
            DecisionAnswerBudgetExhaustedError(execution_id="execution-1", budget=2, observed=2),
            "budget_exhaustion",
            "stop",
            True,
        ),
        (
            DecisionAnswerDeliveryConflictError("delivery identity reused with new content"),
            "stale_binding",
            "refresh_binding",
            False,
        ),
    ],
)
async def test_typed_decision_rejection_survives_runner_facing_coordinator(
    error: ValueError,
    category: str,
    next_action: str,
    budget_exhausted: bool,
) -> None:
    general = _RejectedGeneralSubmission(error)
    state = _State()
    coordinator = ExecutionSubmissionCoordinator(
        _Runtime(),
        _DecisionSubmission(),
        general,
    )

    with pytest.raises(SubmissionRejectedError) as rejected:
        await coordinator.submit(_context(), state, object(), None, managed=False)

    acknowledgement = rejected.value.acknowledgement
    assert acknowledgement.failure_diagnostic is not None
    assert acknowledgement.failure_diagnostic.category == category
    assert acknowledgement.failure_diagnostic.next_action == next_action
    assert acknowledgement.failure_diagnostic.correction_allowed is False
    assert submission_rejection_requires_stop(acknowledgement) is True
    assert state.stopped == [acknowledgement]
    assert state.decision_answer_budget_exhausted is budget_exhausted
    assert general.accepted_records == 0
