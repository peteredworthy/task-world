"""Routine labels enrich graph facts without parsing or collapsing identities."""

from orchestrator.api import graph_run_labels


def test_graph_labels_preserve_explicit_compound_owners() -> None:
    labels = graph_run_labels(
        {
            "id": "routine",
            "name": "Routine",
            "steps": [
                {"id": step, "title": f"Step {step}", "tasks": [{"id": "shared", "title": title}]}
                for step, title in (("a/b", "First"), ("a", "Second"))
            ],
        }
    )
    assert labels.titles({"step_id": "a/b", "task_id": "shared"}) == ("First", "Step a/b")
    assert labels.titles({"step_id": "a", "task_id": "shared"}) == ("Second", "Step a")
    assert labels.titles({"task_id": "shared"}) == (None, None)
    assert labels.titles({"step_id": "a"}) == (None, "Step a")
    assert labels.titles({"task_region_id": "a/shared"}) == (None, None)


def test_missing_routine_labels_remain_unavailable() -> None:
    assert graph_run_labels(None).titles({"task_id": "task"}) == (None, None)
    assert graph_run_labels({}).titles({"step_id": "step"}) == (None, None)
