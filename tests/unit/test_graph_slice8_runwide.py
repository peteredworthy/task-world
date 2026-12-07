"""Run-wide final obligations cannot start while any task unit is open."""

import pytest

from orchestrator.graph import (
    build_projection,
    last_deferred_reasons_view,
    node_states_view,
    task_units_view,
)
from tests.unit.graph_task_unit_harness import UnitRun, unit_routine
from tests.unit.test_graph_planner_task_units import _accepted

pytestmark = pytest.mark.graph_qualification


@pytest.mark.parametrize(
    "kind,role,stage",
    [
        ("check", "acceptance_gate", "final_acceptance"),
        ("verifier", "verifier", "final_audit"),
        ("final_gate", "final_gate", "final_gate"),
        ("final_gate", "final_gate", None),
    ],
)
def test_runwide_obligations_wait_for_units_even_without_explicit_edges(
    kind: str, role: str, stage: str | None
) -> None:
    run = UnitRun(unit_routine(steps=2)).start()
    node = {
        "node_id": "final-obligation",
        "kind": kind,
        "role": role,
        "state": "planned",
        "base_snapshot_selection": "latest_accepted",
    }
    if stage is not None:
        node["semantic_stage"] = stage
    if kind == "check":
        node["command_definition"] = {"argv": ["true"]}
    _, run.events, run.projection = _accepted(run, [{"op": "create_node", "node": node}])
    assert "worker-s-01-t-01" in run.tick()
    run.deliver("worker-s-01-t-01")
    assert {"verifier-s-01-t-01", "check-s-01-t-01-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-01-t-01", verdict="pass")
    run.deliver("check-s-01-t-01-auto_verify-lint", verdict="pass")
    assert sorted(facts.unit.status for facts in task_units_view(run.projection).values()) == [
        "closed",
        "open",
    ]
    grants = run.tick()
    assert "worker-s-02-t-02" in grants
    assert "final-obligation" not in grants
    assert last_deferred_reasons_view(run.projection)["final-obligation"] == "task_unit_not_closed"
    assert node_states_view(build_projection(run.events))["final-obligation"] not in {
        "leased",
        "running",
        "completed",
    }
    run.deliver("worker-s-02-t-02")
    assert {"verifier-s-02-t-02", "check-s-02-t-02-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-02-t-02", verdict="pass")
    run.deliver("check-s-02-t-02-auto_verify-lint", verdict="pass")
    assert all(facts.unit.status == "closed" for facts in task_units_view(run.projection).values())
    grants = run.tick()
    if kind == "verifier":
        # With all units closed, this deliberately edgeless audit still lacks
        # the canonical acceptance evidence required for a recoverable audit.
        assert "final-obligation" not in grants
        assert last_deferred_reasons_view(run.projection)["final-obligation"] == (
            "final_audit_requires_canonical_acceptance_check"
        )
    elif kind == "check":
        # Closing all units removes the run-wide barrier, but it does not
        # create the final acceptance check's required verification authority.
        assert "final-obligation" not in grants
        assert last_deferred_reasons_view(run.projection)["final-obligation"] == (
            "missing_or_inconsistent_final_acceptance_snapshot_evidence"
        )
    else:
        assert "final-obligation" in grants


def test_runwide_acceptance_waits_for_an_exhausted_unit() -> None:
    run = UnitRun(unit_routine(steps=2, revision_budget=1)).start()
    assert "worker-s-01-t-01" in run.tick()
    run.deliver("worker-s-01-t-01")
    assert {"verifier-s-01-t-01", "check-s-01-t-01-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-01-t-01", verdict="pass")
    run.deliver("check-s-01-t-01-auto_verify-lint", verdict="pass")
    assert "worker-s-02-t-02" in run.tick()
    run.deliver("worker-s-02-t-02")
    assert {"verifier-s-02-t-02", "check-s-02-t-02-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-02-t-02", verdict="pass")
    run.deliver("check-s-02-t-02-auto_verify-lint", verdict="fail")
    second = next(
        facts
        for facts in task_units_view(run.projection).values()
        if facts.unit.worker_node_id == "worker-s-02-t-02"
    )
    assert second.unit.status in {"exhausted", "escalating"}
    _, run.events, run.projection = _accepted(
        run,
        [
            {
                "op": "create_node",
                "node": {
                    "node_id": "final-exhausted",
                    "kind": "check",
                    "role": "acceptance_gate",
                    "state": "planned",
                    "semantic_stage": "final_acceptance",
                    "base_snapshot_selection": "latest_accepted",
                    "command_definition": {"argv": ["true"]},
                },
            }
        ],
    )
    assert "final-exhausted" not in run.tick()
    assert node_states_view(build_projection(run.events))["final-exhausted"] not in {
        "leased",
        "running",
        "completed",
    }
