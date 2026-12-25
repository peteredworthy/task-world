"""A planner-created builder that stops without submitting keeps its work and its revision."""

from __future__ import annotations

from orchestrator.graph import (
    accepted_output_records_by_node_port_view,
    boundary_manifest_hash,
    build_projection,
    task_units_view,
)
from tests.unit.graph_task_unit_harness import (
    UnitRun,
    changed_path_entries,
    rejections,
    unit_routine,
)
from tests.unit.test_graph_planner_task_units import _checked_patch, _horizon_ops

WORKER = "worker-implementation-region-new"


def _lease(run: UnitRun) -> list[str]:
    return run.tick(base_snapshot_id="routine-snapshot-record")


def _stop(run: UnitRun, reason: str, changed: int) -> str:
    """End the leased builder's turn after it changed that many files."""
    lease = run.leases.pop(WORKER)
    execution = {
        "execution_id": str(lease["execution_id"]),
        "node_id": WORKER,
        "lease_id": str(lease["lease_id"]),
        "lease_generation": int(lease["generation"]),
    }
    base, cache = str(lease["base_snapshot_id"]), str(lease["cache_authority_hash"])
    tree = "a" * 40
    baseline = run.command(
        "record_runner_baseline",
        {
            **execution,
            "baseline_snapshot_id": base,
            "baseline_snapshot_ref": f"refs/orchestrator/snapshots/{base}",
            "baseline_commit_sha": tree,
            "baseline_tree_sha": tree,
            "entries": [],
            "boundary_hash": boundary_manifest_hash(tree, [], [], cache),
            "cache_authority_hash": cache,
            "cache_roots": [],
        },
    )
    assert not rejections(baseline), baseline.events
    entries = changed_path_entries(execution["execution_id"], changed)
    saved = f"saved-{execution['execution_id']}"
    stopped = run.command(
        "checkpoint_task_builder",
        {
            **execution,
            "final_snapshot_id": saved,
            "final_snapshot_ref": f"refs/orchestrator/snapshots/{saved}",
            "final_commit_sha": tree,
            "final_tree_sha": tree,
            "boundary_hash": boundary_manifest_hash(tree, entries, [], cache),
            "boundary_entries": entries,
            "cache_authority_hash": cache,
            "reason": reason,
            "report": "Half done.",
        },
    )
    assert not rejections(stopped), stopped.events
    return saved


def test_saved_progress_buys_one_idle_turn_and_never_costs_a_review_revision() -> None:
    run = UnitRun(unit_routine(steps=1)).start()
    for _ in range(2):
        for node_id in run.tick():
            run.deliver(node_id)
    _checked_patch(run, _horizon_ops(), patch_id="region-new", accepted=True)

    saved: list[str] = []
    bases: list[str] = []
    states: list[str] = []

    def stop(changed: int, reason: str = "clean_exit") -> None:
        assert _lease(run) == [WORKER]
        bases.append(str(run.leases[WORKER]["base_snapshot_id"]))
        saved.append(_stop(run, reason, changed))
        states.append(run.states()[WORKER])
        assert not accepted_output_records_by_node_port_view(run.projection).get(WORKER)

    stop(changed=1)
    stop(changed=0)
    stop(changed=0)
    assert states == ["planned", "planned", "suspended"]
    assert _lease(run) == []

    # An operator pause and resume gives the builder another turn.
    for command in ("pause", "pause", "resume", "resume"):
        run.command(command, {})
    stop(changed=1, reason="local_repair")
    assert states[-1] == "planned"
    assert _lease(run) == [WORKER]
    bases.append(str(run.leases[WORKER]["base_snapshot_id"]))
    # Each turn starts from the files the previous one left.
    assert bases[1:] == saved

    run.deliver(WORKER)
    unit = task_units_view(run.projection)["region-new"].unit
    assert run.states()[WORKER] == "submitted"
    assert (unit.revision, unit.current_candidate_id) == (1, "candidate-new-1")
    assert [
        (turn.revision, turn.changed_path_count, turn.paused) for turn in unit.builder_checkpoints
    ] == [(1, 1, False), (1, 0, False), (1, 0, True), (1, 1, False)]
    assert not any(event.event_type == "task_revision_opened" for event in run.events)
    assert task_units_view(build_projection(run.events))["region-new"].unit == unit
