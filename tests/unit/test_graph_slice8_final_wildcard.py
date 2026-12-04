"""Run-wide final checks wait for every unit matched by their evidence edge."""

import pytest

from orchestrator.graph import build_projection, node_states_view, task_units_view
from orchestrator.graph_runtime import instantiate_horizon_template
from tests.unit.graph_task_unit_harness import UnitRun, unit_routine
from tests.unit.test_graph_planner_task_units import _accepted

pytestmark = pytest.mark.graph_qualification


@pytest.mark.parametrize("source_kind", ["wildcard", "concrete"])
def test_runwide_final_invariant_waits_for_all_units(source_kind: str) -> None:
    run = UnitRun(unit_routine(steps=2)).start()
    ops = instantiate_horizon_template("final_invariant_region", region_id="world-final")["ops"]
    ops[0]["node"]["command_definition"] = {"argv": ["true"]}
    ops[0]["node"]["base_snapshot_selection"] = "latest_accepted"
    if source_kind == "concrete":
        ops[1]["from_node_id"] = "verifier-s-01-t-01"
        ops[1].pop("from_node_kind", None)
        ops[1].pop("from_node_role", None)
    _, run.events, run.projection = _accepted(run, ops)

    assert "worker-s-01-t-01" in run.tick()
    run.deliver("worker-s-01-t-01")
    assert {"verifier-s-01-t-01", "check-s-01-t-01-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-01-t-01", verdict="pass")
    run.deliver("check-s-01-t-01-auto_verify-lint", verdict="pass")
    assert sorted(facts.unit.status for facts in task_units_view(run.projection).values()) == [
        "closed",
        "open",
    ]

    final = "check-final-invariant-world-final"
    leased = run.tick()
    assert "worker-s-02-t-02" in leased
    assert final not in leased
    assert node_states_view(run.projection)[final] not in {"leased", "running", "completed"}
    assert (
        node_states_view(build_projection(run.events))[final]
        == node_states_view(run.projection)[final]
    )

    run.deliver("worker-s-02-t-02")
    assert {"verifier-s-02-t-02", "check-s-02-t-02-auto_verify-lint"} <= set(run.tick())
    run.deliver("verifier-s-02-t-02", verdict="pass")
    run.deliver("check-s-02-t-02-auto_verify-lint", verdict="pass")
    assert all(facts.unit.status == "closed" for facts in task_units_view(run.projection).values())
    assert final in run.tick()
