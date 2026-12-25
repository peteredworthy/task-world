"""How a decision-v1 brief becomes an independently verified plan.

`tests/integration/test_graph_decision_runtime.py` runs the same four planning
decisions through real dispatch.
"""

from __future__ import annotations

import pytest

from orchestrator.graph import (
    execution_attempts_view,
    leases_view,
    node_payload_view,
    node_states_view,
)
from tests.unit.graph_decision_harness import DecisionRun, batch, stage, standard

REQUIREMENT = "requirement-dynamic-feature-acceptance"


def stages(run: DecisionRun) -> set[str]:
    return {
        str(payload["semantic_stage"])
        for node in node_states_view(run.state)
        if (payload := node_payload_view(run.state, node)) and payload.get("semantic_stage")
    }


@pytest.mark.parametrize("questions", [["Which parser seam should own the feature?"], []])
def test_a_brief_with_or_without_questions_still_needs_an_independently_verified_plan(
    questions: list[str],
) -> None:
    agent = standard(
        [batch("core")],
        initial_planning=lambda _turn: {
            "decision": {
                "questions": questions,
                "rationale": "The specification sets the limits of this plan.",
                "paths_to_inspect": ["docs/dynamic-smoke.md"],
            }
        },
    )
    run = DecisionRun().start().advance(agent, lambda run: len(run.turns) == 1)
    (brief,) = run.records("decision_answer")
    assert brief["value"]["family"] == "discovery_brief"
    snapshot, requirement = brief["value"]["bound_input_record_ids"]
    assert requirement == REQUIREMENT
    assert [snapshot] == [record["record_id"] for record in run.records("routine_snapshot")]
    assert {"discovery", "plan_verification"} <= stages(run)
    assert "successor_planning" not in stages(run)

    run.advance(agent, lambda run: len(run.turns) == 2)
    discovery = run.turns[1]
    assert stage(discovery) == "discovery"
    successor = str(discovery.context.node_payload["decision_successor_node_id"])
    (plan,) = run.records("semantic_artifact", discovery.node)
    assert plan["value"]["schema_id"] == "orchestrator.reliable-plan.decision-plan"
    assert plan["value"]["requirement_ids"] == ["dynamic_feature_acceptance"]
    assert plan["value"]["provenance"] == {
        "source": "agent_submit",
        "execution_id": discovery.context.execution_id,
    }
    assert node_states_view(run.state)[successor] == "planned"
    assert not run.records("verification_report")

    run.advance(agent, lambda run: len(run.turns) == 3)
    (report,) = run.records("verification_report", run.turns[2].node)
    assert report["outcome"] == "passed"
    assert report["evaluated_record_ids"] == [REQUIREMENT, plan["record_id"]]

    run.advance(agent, lambda run: len(run.turns) == 4)
    assert [stage(turn) for turn in run.turns] == [
        "initial_planning",
        "discovery",
        "plan_verification",
        "successor_planning",
    ]
    assert run.turns[3].node == successor
    (answer,) = run.records("decision_answer", successor)
    assert answer["value"]["family"] == "batch_decision"
    assert node_states_view(run.state)[successor] == "completed"
    assert "effectful_batch" in stages(run)
    assert not any(lease.state == "active" for lease in leases_view(run.state).values())
    attempts = execution_attempts_view(run.state)
    assert set(attempts) == {turn.context.execution_id for turn in run.turns}
    assert len(attempts) == 4
    assert {attempt.state for attempt in attempts.values()} == {"finalized"}
