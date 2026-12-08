"""Routine `{{context.<name>}}` placeholders render from `context_from` files (defect 4).

The compiler keeps each `context_from` source as a context-source node that
points at a worktree path. Dispatch reads the files a task's text refers to and
the prompt builder substitutes them, so workers, verifiers and escalation
planners see the context instead of the literal placeholder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from orchestrator.config import RoutineConfig
from orchestrator.graph import (
    FakeClock,
    SequentialIdGenerator,
    compile_routine,
    initial_projection,
    node_kinds_view,
    node_payload_view,
    node_roles_view,
    reduce_event,
    task_context_sources_view,
)
from orchestrator.graph_runtime import GraphDispatchContext, render_graph_node_prompt
from orchestrator.graph_runtime.errors import InvalidExecutionContractError
from orchestrator.graph_runtime.task_context import (
    MAX_TASK_CONTEXT_CHARS,
    extract_markdown_section,
    load_task_context_values,
    task_context_values_for_node,
)

from tests.unit.graph_task_unit_harness import (
    UnitInvariantOracle,
    UnitRun,
    Verdict,
    rejections,
)

INTENT = "Players can pause the garden clock from the settings menu."
CRITERIA = "## Must\n- The clock stops while paused.\n## Later\n- Keyboard shortcut."
TASK_CONTEXT = (
    "Implement the change.\n\nINTENT:\n{{context.intent}}\n\n"
    "SUCCESS CRITERIA:\n{{context.criteria}}\n"
)
WORKER = "worker-s-01-t-01"
VERIFIER = "verifier-s-01-t-01"
ESCALATION = "escalate-worker-s-01-t-01"


def _routine(
    *,
    task_context: str = TASK_CONTEXT,
    context_from: list[dict[str, Any]] | None = None,
    revision_budget: int = 3,
) -> RoutineConfig:
    sources = (
        context_from
        if context_from is not None
        else [
            {"artifact": "docs/intent.md", "as": "intent"},
            {"artifact": "docs/criteria.md", "as": "criteria", "section": "Must"},
        ]
    )
    return RoutineConfig.model_validate(
        {
            "id": "context-routine",
            "name": "Context routine",
            "steps": [
                {
                    "id": "S-01",
                    "title": "Build",
                    "tasks": [
                        {
                            "id": "T-01",
                            "title": "Build it",
                            "task_context": task_context,
                            "context_from": sources,
                            "retry": {"max_attempts": revision_budget},
                            "requirements": [{"id": "REQ-1", "desc": "The clock pauses"}],
                            "verifier": {"rubric": [{"id": "R1", "text": "Does it pause?"}]},
                        }
                    ],
                }
            ],
        }
    )


def _worktree(tmp_path: Path, files: dict[str, str]) -> Path:
    for relative, text in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


def _run(routine: RoutineConfig) -> UnitRun:
    run = UnitRun(routine)
    run.after_command.append(UnitInvariantOracle())
    return run.start()


async def _context(run: UnitRun, node_id: str, worktree: Path) -> GraphDispatchContext:
    lease = run.leases[node_id]
    role = node_roles_view(run.projection).get(node_id, "")
    payload = node_payload_view(run.projection, node_id) or {}
    return GraphDispatchContext(
        run_id=run.run_id,
        node_id=node_id,
        node_kind=node_kinds_view(run.projection)[node_id],
        node_role=role,
        node_payload=payload,
        requirements=[],
        worktree_path=str(worktree),
        lease_id=str(lease["lease_id"]),
        lease_generation=int(lease["generation"]),
        execution_id=str(lease["execution_id"]),
        base_snapshot_id=str(lease["base_snapshot_id"]),
        dispatch_event_id=f"dispatch-{node_id}",
        graph_projection=run.projection,
        graph_events=list(run.events),
        task_context_values=await task_context_values_for_node(
            run.projection, node_id, role, payload, worktree
        ),
    )


def _deliver(run: UnitRun, node_id: str, verdict: Verdict = "pass") -> None:
    result = run.deliver(node_id, verdict=verdict)
    assert not rejections(result), [event.payload for event in rejections(result)]


def test_the_compiled_graph_keeps_each_task_context_source_in_routine_order() -> None:
    routine = _routine(
        context_from=[
            {"artifact": "docs/intent.md", "as": "intent"},
            {"artifact": "docs/notes.md", "as": "notes", "required": False},
            {"artifact": "docs/criteria.md", "as": "criteria", "section": "Must"},
        ]
    )
    projection = initial_projection()
    for event in compile_routine(routine, FakeClock(), SequentialIdGenerator(), run_id="ctx"):
        projection = reduce_event(projection, event)
    region = str((node_payload_view(projection, WORKER) or {})["task_region_id"])

    sources = task_context_sources_view(projection, region)

    assert [(source["as"], source["artifact"], source["required"]) for source in sources] == [
        ("intent", "docs/intent.md", True),
        ("notes", "docs/notes.md", False),
        ("criteria", "docs/criteria.md", True),
    ]
    assert sources[2]["section"] == "Must"
    assert task_context_sources_view(projection, "no-such-region") == []


def test_both_placeholder_spellings_render_and_unreferenced_sources_are_not_read(
    tmp_path: Path,
) -> None:
    worktree = _worktree(tmp_path, {"docs/intent.md": INTENT, "docs/plan.md": "the plan"})
    sources = [
        {"artifact": "docs/intent.md", "as": "intent", "required": True},
        {"artifact": "docs/plan.md", "as": "context.plan", "required": True},
        {"artifact": "docs/missing.md", "as": "unused", "required": True},
    ]

    values = load_task_context_values(
        worktree, sources, ["{{context.intent}} and {{context.plan}}"]
    )

    assert values["context.intent"] == INTENT
    assert values["intent"] == INTENT
    assert values["context.plan"] == "the plan"
    assert "unused" not in values


def test_a_section_is_extracted_and_a_token_limit_truncates_with_the_path(
    tmp_path: Path,
) -> None:
    worktree = _worktree(tmp_path, {"docs/criteria.md": CRITERIA, "docs/long.md": "x" * 1000})
    sources = [
        {"artifact": "docs/criteria.md", "as": "criteria", "section": "must"},
        {"artifact": "docs/long.md", "as": "long", "max_tokens": 10},
    ]

    values = load_task_context_values(worktree, sources, ["{{context.criteria}} {{context.long}}"])

    assert values["context.criteria"] == "- The clock stops while paused."
    assert values["context.long"] == (
        "x" * 40 + "\n[...truncated; the full text is in docs/long.md]"
    )
    assert extract_markdown_section(CRITERIA, "Nowhere") == ""


def test_all_sources_share_one_budget(tmp_path: Path) -> None:
    half = MAX_TASK_CONTEXT_CHARS // 2
    worktree = _worktree(
        tmp_path, {f"docs/{name}.md": name[0] * (half + 10) for name in ("a", "b", "c")}
    )
    sources = [{"artifact": f"docs/{name}.md", "as": name} for name in ("a", "b", "c")]

    values = load_task_context_values(worktree, sources, ["{{a}} {{b}} {{c}}"])

    assert values["a"].startswith("a" * (half + 10))
    assert values["b"].startswith("b" * (half - 10) + "\n[...truncated")
    assert values["c"].startswith("\n[...truncated; the full text is in docs/c.md]")


def test_a_missing_required_source_fails_dispatch_and_an_optional_one_is_noted(
    tmp_path: Path,
) -> None:
    (tmp_path.parent / "outside.md").write_text("not in the worktree")
    optional = [{"artifact": "docs/notes.md", "as": "notes", "required": False}]
    assert load_task_context_values(tmp_path, optional, ["{{context.notes}}"]) == {
        "notes": "[context 'notes' unavailable: docs/notes.md was not found]",
        "context.notes": "[context 'notes' unavailable: docs/notes.md was not found]",
    }

    for artifact in ("docs/intent.md", "../outside.md"):
        required = [{"artifact": artifact, "as": "intent", "required": True}]
        with pytest.raises(InvalidExecutionContractError, match=f"'intent'.*{artifact}"):
            load_task_context_values(tmp_path, required, ["{{context.intent}}"])


async def test_the_worker_prompt_carries_the_context_instead_of_the_placeholder(
    tmp_path: Path,
) -> None:
    worktree = _worktree(tmp_path, {"docs/intent.md": INTENT, "docs/criteria.md": CRITERIA})
    run = _run(_routine())
    assert run.tick() == [WORKER]

    prompt = render_graph_node_prompt(await _context(run, WORKER, worktree))

    assert f"INTENT:\n{INTENT}" in prompt
    assert "SUCCESS CRITERIA:\n- The clock stops while paused." in prompt
    assert "Keyboard shortcut" not in prompt
    assert "{{context." not in prompt


async def test_the_verifier_sees_the_context_once_with_the_packet_pointing_at_it(
    tmp_path: Path,
) -> None:
    worktree = _worktree(tmp_path, {"docs/intent.md": INTENT, "docs/criteria.md": CRITERIA})
    run = _run(_routine())
    assert run.tick() == [WORKER]
    _deliver(run, WORKER)
    assert VERIFIER in run.tick()

    prompt = render_graph_node_prompt(await _context(run, VERIFIER, worktree))

    assert prompt.count(INTENT) == 1
    objective_line = next(line for line in prompt.splitlines() if line.startswith("Objective: "))
    assert objective_line == "Objective: Implement the change."
    assert f"INTENT:\n{INTENT}" in prompt
    packet = json.loads(
        prompt.splitlines()[prompt.splitlines().index("Verifier context packet:") + 1]
    )
    assert "[context 'intent': shown under Objective above]" in packet["objective"]
    assert "{{context." not in prompt


async def test_the_escalation_planner_reads_the_unit_task_context(tmp_path: Path) -> None:
    worktree = _worktree(tmp_path, {"docs/intent.md": INTENT, "docs/criteria.md": CRITERIA})
    run = _run(_routine(revision_budget=1))
    assert run.tick() == [WORKER]
    _deliver(run, WORKER)
    evaluators = run.tick()
    assert VERIFIER in evaluators
    for node_id in evaluators:
        _deliver(run, node_id, "fail" if node_id == VERIFIER else "pass")
    assert run.tick() == [ESCALATION]

    prompt = render_graph_node_prompt(await _context(run, ESCALATION, worktree))

    assert f"INTENT:\n{INTENT}" in prompt
    assert "{{context." not in prompt


async def test_text_without_placeholders_reads_no_files(tmp_path: Path) -> None:
    run = _run(_routine(task_context="Implement the change."))
    assert run.tick() == [WORKER]

    context = await _context(run, WORKER, tmp_path)

    assert context.task_context_values == {}
    assert "Implement the change." in render_graph_node_prompt(context)
