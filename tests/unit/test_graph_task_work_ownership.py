"""Current families are ordered by provenance before phase-local retry counters."""

from typing import Literal
import pytest
from orchestrator.graph import TaskVerificationAuthority
from orchestrator.graph_runtime import GraphTaskWorkValue, current_task_work_owners


def fact(
    node: str,
    kind: Literal["worker", "verifier"],
    attempt: int,
    position: int | None,
    *,
    candidate: str | None = None,
    ready: bool = False,
) -> GraphTaskWorkValue:
    return GraphTaskWorkValue(
        node_id=node,
        kind=kind,
        attempt_number=attempt,
        work_position=None if ready else position,
        candidate_work_position=10
        if node == "worker"
        else position
        if node == "old-worker"
        else None,
        ready_position=position if ready else None,
        ready=ready,
        candidate_ids=() if candidate is None else (candidate,),
    )


def authority() -> TaskVerificationAuthority:
    return TaskVerificationAuthority(
        candidate_id="current",
        candidate_position=11,
        candidate_node_id="worker",
        report_id="report",
        report_position=13,
        node_id="verifier",
    )


def family(old_attempt: int = 3) -> tuple[GraphTaskWorkValue, ...]:
    return (
        fact("old-worker", "worker", old_attempt, 1),
        fact("old-verifier", "verifier", old_attempt, 3, candidate="old"),
        fact("worker", "worker", 2, 10),
        fact("verifier", "verifier", 2, 12, candidate="current"),
    )


@pytest.mark.parametrize("old_attempt", [0, 1, 3, 99])
@pytest.mark.parametrize("reverse", [False, True])
def test_old_counters_and_row_order_do_not_own_current_family(
    old_attempt: int, reverse: bool
) -> None:
    values = family(old_attempt)
    assert current_task_work_owners(
        tuple(reversed(values)) if reverse else values, authority()
    ) == frozenset({"worker", "verifier"})


@pytest.mark.parametrize("ready", [False, True])
@pytest.mark.parametrize("reused", [False, True])
def test_new_worker_incarnation_replaces_verified_family_even_with_old_candidate_input(
    ready: bool, reused: bool
) -> None:
    node = "worker" if reused else "replacement"
    values = tuple(value for value in family() if value.node_id != node)
    values += (fact(node, "worker", 2, 14, candidate="old", ready=ready),)
    assert current_task_work_owners(values, authority()) == frozenset({node})


@pytest.mark.parametrize(
    "candidate,expected", [("old", {"worker", "verifier"}), ("current", {"worker", "later"})]
)
def test_later_verifier_work_must_belong_to_current_candidate(
    candidate: str, expected: set[str]
) -> None:
    values = family() + (fact("later", "verifier", 3, 20, candidate=candidate),)
    assert current_task_work_owners(values, authority()) == frozenset(expected)


def test_never_run_pending_verifier_cannot_override_current_report() -> None:
    values = family() + (fact("pending", "verifier", 99, None, candidate="current"),)
    assert current_task_work_owners(values, authority()) == frozenset({"worker", "verifier"})


def test_latest_exact_report_supersedes_earlier_sibling_execution() -> None:
    values = family() + (fact("earlier-sibling", "verifier", 99, 20, candidate="current"),)
    latest_report = authority().model_copy(update={"report_position": 30})
    assert current_task_work_owners(values, latest_report) == frozenset({"worker", "verifier"})


def test_equal_current_worker_provenance_is_unavailable() -> None:
    values = family() + (fact("a", "worker", 2, 20), fact("z", "worker", 99, 20))
    assert current_task_work_owners(values, authority()) is None


def test_missing_candidate_producer_does_not_fallback_to_historical_numeric_max() -> None:
    values = tuple(value for value in family() if value.node_id != "worker")
    assert current_task_work_owners(values, authority()) is None


def test_accepted_candidate_retains_exact_family_against_late_historical_work() -> None:
    values = family() + (fact("late-historical", "worker", 99, 20),)
    assert current_task_work_owners(values, authority(), accepted=True) == frozenset(
        {"worker", "verifier"}
    )


def test_candidate_entity_name_cannot_replace_exact_candidate_record_binding() -> None:
    exact = authority().model_copy(update={"candidate_record_id": "current-record"})
    values = family() + (fact("wrong-record", "verifier", 99, 20, candidate="current"),)
    assert current_task_work_owners(values, exact) == frozenset({"worker", "verifier"})
    values = family() + (fact("right-record", "verifier", 3, 20, candidate="current-record"),)
    assert current_task_work_owners(values, exact) == frozenset({"worker", "right-record"})


def test_late_candidate_receipt_uses_producing_incarnation_instead_of_acceptance() -> None:
    late = TaskVerificationAuthority(
        candidate_id="late",
        candidate_position=99,
        candidate_node_id="old-worker",
        candidate_record_id="late",
    )
    assert current_task_work_owners(family(), late) == frozenset({"worker"})


def test_missing_exact_candidate_incarnation_is_unavailable() -> None:
    values = tuple(
        value.model_copy(update={"candidate_work_position": None})
        if value.node_id == "worker"
        else value
        for value in family()
    )
    assert current_task_work_owners(values, authority()) is None
