#!/usr/bin/env python3
"""Refresh repeated transition-completion status and cross-document links.

The replacements are intentionally exact: an unexpected pre-completion shape
fails rather than silently editing the wrong prose. A completed replacement is
accepted unchanged, making the script safe to rerun after formatting.
"""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REPLACEMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "docs/reviews/centralize-transition-decisions-ledger.md": (
        (
            "## Current integration status — 2026-09-26",
            "## Current completion status — 2026-09-26",
        ),
        (
            "[the implementer handoff](transition-completion-handoff.md). Setup is a separate\n"
            "acceptance scope; the original R1–R8/F1–F8 target is still incomplete.",
            "[the historical implementer handoff](transition-completion-handoff.md). Bounded\n"
            "tasks P/M/G/O/A and the task-V gate/correction rounds are integrated; only normal hooks,\n"
            "the exact final revision, and the next fresh Astra Medium full-target review remain pending.",
        ),
        (
            "A known gap\nis not an accepted defect: P/M/G/O/A are the named work remaining for completion.",
            "The handoff and older gap-finder rows are historical evidence, not current status. Normal\n"
            "hooks, exact final revision, and the next fresh Astra Medium review remain pending.",
        ),
        (
            "tasks P/M/G/O/A are integrated; task V final gates and fresh review remain pending.",
            "tasks P/M/G/O/A and the task-V gate/correction rounds are integrated; only normal hooks,\n"
            "the exact final revision, and the next fresh Astra Medium full-target review remain pending.",
        ),
        (
            "The handoff is historical evidence, not the current task list. Final gate and fresh-review\n"
            "results remain pending and must be recorded here before declaring R1–R8/F1–F8 complete.",
            "The handoff and older gap-finder rows are historical evidence, not current status. Normal\n"
            "hooks, exact final revision, and the next fresh Astra Medium review remain pending.",
        ),
    ),
    "docs/reviews/transition-integration-evidence/README.md": (
        ("# Selective integration evidence", "# Transition completion evidence"),
        (
            "Target: `codex/transition-completion`, checkpoint `603619991` plus preserved dirty\n"
            "work and the selective integration. The original R1–R8/F1–F8 task is not complete.\n"
            "See [the bounded handoff](../transition-completion-handoff.md) and\n"
            "[identical builder/verifier criteria](../transition-integration-criteria.md).",
            "Target: `codex/transition-completion`, based on checkpoint `603619991` plus the\n"
            "integrated P/M/G/O/A completion rounds. The bounded handoff is historical setup\n"
            "evidence; current ownership and status live in the ownership inventory and ledger.\n"
            "Task-V gates and the late Astra-triggered correction rounds pass. Exact final revision,\n"
            "normal hooks, and the next fresh Astra Medium full-target review remain pending.",
        ),
        (
            "Final task-V gates, revision, hooks, and fresh Astra review remain pending.",
            "Task-V gates and the late Astra-triggered correction rounds pass. Exact final revision,\n"
            "normal hooks, and the next fresh Astra Medium full-target review remain pending.",
        ),
    ),
    "docs/ARCHITECTURE.md": (
        (
            "The [integrated completion handoff](reviews/transition-completion-handoff.md) defines\n"
            "bounded remaining continuation, graph, adapter and availability tasks and their contracts.",
            "The [transition ownership inventory](reviews/centralize-transition-decisions-ownership.md)\n"
            "defines the completed P/M/G/O/A contracts; the integration handoff is historical setup evidence.",
        ),
    ),
    "AGENTS.md": (
        (
            "`docs/reviews/transition-completion-handoff.md` for bounded remaining completion\n"
            "tasks and protected integration contracts.",
            "`docs/reviews/centralize-transition-decisions-ownership.md` for current owners,\n"
            "physical-stop evidence, retained exceptions, and protected integration contracts.",
        ),
    ),
    "docs/reviews/centralize-transition-decisions-ownership.md": (
        (
            "The [requirements ledger](centralize-transition-decisions-ledger.md) records validation of these contracts.",
            "The [requirements ledger](centralize-transition-decisions-ledger.md) records bounded validation and the pending final gates for these contracts.",
        ),
    ),
}

COUNTED_REPLACEMENTS: dict[str, tuple[tuple[str, str, int], ...]] = {
    "docs/reviews/centralize-transition-decisions-ledger.md": (
        ("7,629", "7,630", 4),
        ("8+60", "8+61", 6),
        ("8 timing + 60", "8 timing + 61", 1),
    ),
    "docs/reviews/transition-integration-evidence/README.md": (
        ("7,629", "7,630", 2),
        ("8+60", "8+61", 1),
        ("8 timing + 60", "8 timing + 61", 1),
    ),
}


def main() -> None:
    for relative, replacements in REPLACEMENTS.items():
        path = ROOT / relative
        original = path.read_text()
        updated = original
        for before, after in replacements:
            count = updated.count(before)
            if count == 1:
                updated = updated.replace(before, after)
            elif count == 0 and after in updated:
                continue
            else:
                raise RuntimeError(f"unexpected anchor count {count} in {relative}: {before!r}")
        if updated != original:
            path.write_text(updated)
            print(relative)
    for relative, replacements in COUNTED_REPLACEMENTS.items():
        path = ROOT / relative
        original = path.read_text()
        updated = original
        for before, after, expected_count in replacements:
            count = updated.count(before)
            if count == expected_count:
                updated = updated.replace(before, after)
            elif count == 0 and updated.count(after) >= expected_count:
                continue
            else:
                raise RuntimeError(
                    f"unexpected counted anchor {count} in {relative}; "
                    f"expected {expected_count}: {before!r}"
                )
        if updated != original:
            path.write_text(updated)
            print(relative)


if __name__ == "__main__":
    main()
