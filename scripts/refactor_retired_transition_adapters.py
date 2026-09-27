#!/usr/bin/env python3
"""Remove retired transition adapters and migrate their legacy scenario tests.

This deliberately scoped codemod uses exact inventories and anchors. It fails
if the expected source shape changes, prints every changed file, and is
idempotent after a successful run.
"""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEST_FILES = (
    "tests/integration/test_conditional_steps.py",
    "tests/integration/test_repeat_for_edge_cases.py",
    "tests/unit/test_backward_transitions.py",
    "tests/unit/test_config_models.py",
    "tests/unit/test_human_interaction_transitions.py",
    "tests/unit/test_repeat_for_expansion.py",
    "tests/unit/test_revert_task_to_phase_start.py",
    "tests/unit/test_task_transitions.py",
    "tests/unit/test_transitions_recovering_force_accept.py",
)
RENAMES = {
    "transition_to_building": "apply_to_building_decision",
    "transition_to_verifying": "apply_to_verifying_decision",
    "transition_to_recovering": "apply_to_recovering_decision",
    "transition_to_pending_clarification": "apply_to_pending_clarification_decision",
    "transition_from_clarification": "apply_from_clarification_decision",
    "transition_to_pending_approval": "apply_to_pending_approval_decision",
    "transition_from_approval": "apply_from_approval_decision",
    "transition_after_verification": "apply_after_verification_decision",
    "transition_force_accept": "apply_force_accept_decision",
    "check_step_progression": "apply_step_progression_decision",
    "check_run_completion": "apply_run_completion_decision",
}
EXPECTED_TOTALS = {
    "transition_to_building": 9,
    "transition_to_verifying": 10,
    "transition_to_recovering": 8,
    "transition_to_pending_clarification": 5,
    "transition_from_clarification": 7,
    "transition_to_pending_approval": 5,
    "transition_from_approval": 15,
    "transition_after_verification": 17,
    "transition_force_accept": 11,
    "check_step_progression": 48,
    "check_run_completion": 8,
}
HELPERS = frozenset(RENAMES.values())


def _rewrite_imports(text: str) -> str:
    """Move renamed helpers out of production imports into the test adapter."""
    tree = ast.parse(text)
    edits: list[tuple[int, int, str]] = []
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.module != "orchestrator.workflow":
            continue
        helper_aliases = [alias for alias in node.names if alias.name in HELPERS]
        if not helper_aliases:
            continue
        retained = [alias for alias in node.names if alias.name not in HELPERS]
        if any(alias.asname is not None for alias in helper_aliases):
            raise RuntimeError("helper import aliases are outside the codemod contract")
        replacement: list[str] = []
        if retained:
            retained_names = ", ".join(alias.name for alias in retained)
            replacement.append(f"from orchestrator.workflow import {retained_names}\n")
        helper_names = ", ".join(sorted(alias.name for alias in helper_aliases))
        replacement.append(f"from tests.legacy_decision_helpers import {helper_names}\n")
        start = offsets[node.lineno - 1] + node.col_offset
        end = offsets[node.end_lineno - 1] + node.end_col_offset
        edits.append((start, end, "".join(replacement).rstrip("\n")))
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def _replace_exact_block(path: Path, start: str, end: str, replacement: str = "") -> bool:
    text = path.read_text()
    if start not in text:
        if replacement and replacement in text:
            return False
        raise RuntimeError(f"missing start anchor in {path.relative_to(ROOT)}: {start!r}")
    if text.count(start) != 1:
        raise RuntimeError(f"ambiguous start anchor in {path.relative_to(ROOT)}: {start!r}")
    start_index = text.index(start)
    end_index = text.find(end, start_index)
    if end_index < 0:
        raise RuntimeError(f"missing end anchor in {path.relative_to(ROOT)}: {end!r}")
    updated = text[:start_index] + replacement + text[end_index:]
    path.write_text(updated)
    return True


def _remove_exports(path: Path) -> bool:
    text = path.read_text()
    changed = False
    for name in RENAMES:
        for form in (f"    {name},\n", f'    "{name}",\n'):
            count = text.count(form)
            if count > 1:
                raise RuntimeError(f"ambiguous export {name!r} in {path.relative_to(ROOT)}")
            if count == 1:
                text = text.replace(form, "")
                changed = True
    if changed:
        path.write_text(text)
    return changed


def main() -> None:
    texts = {relative: (ROOT / relative).read_text() for relative in TEST_FILES}
    actual = {name: sum(text.count(name) for text in texts.values()) for name in RENAMES}
    if any(actual.values()):
        if actual != EXPECTED_TOTALS:
            raise RuntimeError(f"test inventory changed; expected {EXPECTED_TOTALS}, got {actual}")
        for relative, original in texts.items():
            updated = original
            for old, new in RENAMES.items():
                updated = updated.replace(old, new)
            updated = _rewrite_imports(updated)
            if updated != original:
                (ROOT / relative).write_text(updated)
                print(relative)

    transitions = ROOT / "src/orchestrator/workflow/engine/transitions.py"
    source = transitions.read_text()
    removal_specs = (
        (
            "def _apply_task_decision_to_legacy_object(",
            "# --- Step and Run completion (pure functions) ---",
        ),
        ("def check_step_progression(", "def _find_step_config("),
        ("def check_run_completion(", "# --- Backward Transitions ---"),
    )
    present = [start in source for start, _ in removal_specs]
    if any(present) and not all(present):
        raise RuntimeError(f"partial retired-adapter source inventory: {present}")
    if all(present):
        for start, end in removal_specs:
            _replace_exact_block(transitions, start, end)
            print(transitions.relative_to(ROOT))

    for relative in (
        "src/orchestrator/workflow/engine/__init__.py",
        "src/orchestrator/workflow/__init__.py",
    ):
        if _remove_exports(ROOT / relative):
            print(relative)


if __name__ == "__main__":
    main()
