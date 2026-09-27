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
            "tasks P/M/G/O/A and the task-V gate/correction rounds are integrated; only normal commit\n"
            "hooks and the required fresh Astra Medium full-target review remain pending.",
        ),
        (
            "A known gap\nis not an accepted defect: P/M/G/O/A are the named work remaining for completion.",
            "The handoff and older gap-finder rows are historical evidence, not current status. Normal\n"
            "commit hooks and the required fresh Astra Medium review remain pending.",
        ),
        (
            "tasks P/M/G/O/A are integrated; task V final gates and fresh review remain pending.",
            "tasks P/M/G/O/A and the task-V gate/correction rounds are integrated; only normal commit\n"
            "hooks and the required fresh Astra Medium full-target review remain pending.",
        ),
        (
            "The handoff is historical evidence, not the current task list. Final gate and fresh-review\n"
            "results remain pending and must be recorded here before declaring R1–R8/F1–F8 complete.",
            "The handoff and older gap-finder rows are historical evidence, not current status. Normal\n"
            "commit hooks and the required fresh Astra Medium review remain pending.",
        ),
        (
            "| R3 / F1 | Writer-reserve/reload protects grades, approvals, attempts, fan-out and progression evidence; external results revalidate exact execution identity. Graph clarification delivery now captures and validates canonical position before inspection and again after awaits/retry, together with the full continuation identity. | validated — independent pre-position correction validation passed continuation 7, graph superset 367 and product 60. |",
            "| R3 / F1 | Writer-reserve/reload protects grades, approvals, attempts, fan-out and progression evidence; external results revalidate exact execution identity. Graph clarification delivery now captures and validates canonical position before inspection and again after awaits/retry, together with the full continuation identity. | validated — independent lifecycle-intent correction validation passed continuation 9 and the selected graph suite 175. |",
        ),
        (
            "| R5,R6 / F6 | Graph continuation is bound to the answered request, exact PAUSE/RESUME obligations, canonical position, and the pending lifecycle intent observed inside the controller write transaction. Deterministic SQLite barriers prove queued and accepted PAUSE/CANCEL intent wins even when graph position is unchanged, with no stale edge, driver arm, or blocked RESUME obligation. Quiescence/finalization receipts remain separate from legacy status. | implemented-unproven — focused continuation acceptance passes 9 cases; broader graph/product/qualification gates and independent validation remain. |",
            "| R5,R6 / F6 | Graph continuation is bound to the answered request, exact PAUSE/RESUME obligations, canonical position, and the pending lifecycle intent observed inside the controller write transaction. Deterministic real-SQLite barriers prove an accepted or queued PAUSE or CANCEL at an unchanged graph head mechanically prevents automatic identified resume under the guarded transaction, with no stale edge, driver arm, or blocked RESUME obligation. Quiescence/finalization receipts remain separate from legacy status. | validated — independent validation passed continuation 9, selected graph 175, and graph qualification 8+63. |",
        ),
        (
            "| R8 / F8 | Product probes, deterministic lifecycle, bounded independent validations and final repository gates pass. `make test`: 7,630 passed/5 skipped; graph qualification 8+61; UI 504. `make test-slow`: 578 passed/1 skipped. | implemented-unproven only for normal hooks, exact final revision, and the next fresh Astra Medium full-target review. |",
            "| R8 / F8 | Product probes, deterministic lifecycle, bounded independent validations and final repository gates pass. `make test`: 7,632 passed/5 skipped; graph qualification 8+63; UI 504. `make test-slow`: 578 passed/1 skipped. | implemented-unproven only for normal commit hooks and the required fresh Astra Medium full-target review. |",
        ),
        (
            "| R5 | Graph kernel owns graph; legacy owns legacy. Preserve retention, resume config, diagnostics, reopen, pending stop, quiescence and accepted-tree finalization. Resource facts cannot become lifecycle authority. | Graph command/kernel, identified obligations and public lifecycle view remain separate from guarded legacy policy; continuation retries validate canonical position and identity. | Mixed-mode, stale-row, late clarification race, shutdown/quiescence and finalization paths pass through canonical readback. | Graph correction set 32, qualification 8+61 and the 578-case slow gate pass. | validated | None identified. |",
            "| R5 | Graph kernel owns graph; legacy owns legacy. Preserve retention, resume config, diagnostics, reopen, pending stop, quiescence and accepted-tree finalization. Resource facts cannot become lifecycle authority. | Graph command/kernel, identified obligations and public lifecycle view remain separate from guarded legacy policy; continuation retries validate canonical position, identity and pending lifecycle intent inside the guarded transaction. | Real-SQLite unchanged-head PAUSE/CANCEL races, mixed-mode, stale-row, shutdown/quiescence and finalization paths pass through canonical readback. | Continuation 9, selected graph 175, qualification 8+63 and the 578-case slow gate pass. | validated | None identified. |",
        ),
        (
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the late Astra-triggered graph race and terminal early-return gaps received fresh counterexamples and independent validation. | All product probes and deterministic lifecycle pass. | `make test`: 7,630 passed/5 skipped, graph 8+61, UI 504; `make test-slow`: 578 passed/1 skipped; all static/architecture/delegation checks pass. | implemented-unproven | Normal commit hooks, exact final revision and the next fresh Astra Medium full-target review remain. |",
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the late lifecycle-intent race received real-SQLite counterexamples and independent validation. | All product probes and deterministic lifecycle pass. | `make test`: 7,632 passed/5 skipped, graph 8+63, UI 504; `make test-slow`: 578 passed/1 skipped; all static/architecture/delegation checks pass. | implemented-unproven | Normal commit hooks and the required fresh Astra Medium full-target review remain. |",
        ),
        (
            "| F1 / R2,R3,R8 | Guard current grades, attempts, approvals, diagnostics, step and child evidence through accepted writes; load after reservation or validate evidence tokens; external work revalidates. | Reservations/reloads or exact evidence identities protect every consumed legacy fact; graph continuation captures pre-inspection position and rechecks canonical position/identity after awaits. | Two-session legacy races and pre-/post-inspection graph barriers reject stale acceptance with no stale edge/driver arm. | Continuation 7, graph superset 367, product 60 and full gates pass independently. | validated | None identified. |",
            "| F1 / R2,R3,R8 | Guard current grades, attempts, approvals, diagnostics, step and child evidence through accepted writes; load after reservation or validate evidence tokens; external work revalidates. | Reservations/reloads or exact evidence identities protect every consumed legacy fact; graph continuation rechecks position, identity and pending lifecycle intent under its guarded transaction. | Two-session legacy races and real-SQLite unchanged-head PAUSE/CANCEL barriers reject stale acceptance with no stale edge/driver arm. | Continuation 9, selected graph 175 and full gates pass independently. | validated | None identified. |",
        ),
        (
            "| F6 / R5,R6,R8 | Graph kernel stays independent; retain physical safety and durable replay/receipt semantics; audit physical-stop evidence. | Canonical obligations, pre-/post-inspection position checks, quiescence, finalization receipts and compatibility rows remain separate; legacy physical-stop sites are categorized by evidence. | Graph recovery, shutdown, both clarification race windows, archival projection and finalization pass through canonical views. | Graph superset 367, product 60, qualification 8+61 and slow gate pass. | validated | None identified. |",
            "| F6 / R5,R6,R8 | Graph kernel stays independent; retain physical safety and durable replay/receipt semantics; audit physical-stop evidence. | Canonical obligations, transactional pending-intent checks, quiescence, finalization receipts and compatibility rows remain separate; legacy physical-stop sites are categorized by evidence. | Real-SQLite accepted/queued PAUSE or CANCEL at an unchanged head prevents automatic identified resume; graph recovery, shutdown, archival projection and finalization remain canonical. | Continuation 9, selected graph 175, qualification 8+63 and slow gate pass. | validated | None identified. |",
        ),
        (
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners, corrections and proof. | All probes, deterministic lifecycle and independent correction validations pass. | `make test` 7,630/5 skipped, graph 8+61, UI 504; `make test-slow` 578/1 skipped; static/architecture/delegation pass. | implemented-unproven | Normal commit hooks, exact final revision and the next fresh Astra Medium full-target review remain. |",
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners, corrections and proof. | All probes, deterministic lifecycle and independent correction validations pass. | `make test` 7,632/5 skipped, graph 8+63, UI 504; `make test-slow` 578/1 skipped; static/architecture/delegation pass. | implemented-unproven | Normal commit hooks and the required fresh Astra Medium full-target review remain. |",
        ),
        (
            "tasks P/M/G/O/A and the task-V gate/correction rounds are integrated; only normal hooks,\n"
            "the exact final revision, and the next fresh Astra Medium full-target review remain pending.",
            "tasks P/M/G/O/A and the task-V gate/correction rounds are integrated; only normal commit\n"
            "hooks and the required fresh Astra Medium full-target review remain pending.",
        ),
        (
            "hooks, exact final revision, and the next fresh Astra Medium review remain pending.",
            "commit hooks and the required fresh Astra Medium review remain pending.",
        ),
        (
            "- 2026-09-26 pending-intent atomicity Builder: deterministic real-SQLite acceptance-barrier cases inserted accepted PAUSE and CANCEL obligations after the final continuation evidence read while proving the graph head did not move. The graph controller now derives and rechecks pending-stop evidence under its `BEGIN IMMEDIATE` transaction for identified automatic resumes, and the graph kernel rejects that edge. Both stops eventually apply; the stale RESUME resolves as an applied no-op, with no continuation edge or driver arm. Existing queued-CANCEL coverage and the complete continuation acceptance file pass 9 cases; the graph lifecycle/continuation/product superset passes 328, graph qualification passes 8 timing + 63 other cases, the graph product probe retains paused/manual_pause, and graph lifecycle, signal routing, transition ownership and module-import checks pass. Independent verification remains pending.",
            "- 2026-09-26 pending-intent atomicity correction: independent validation passed. Deterministic real-SQLite barriers prove an accepted or queued PAUSE or CANCEL at an unchanged graph head mechanically prevents automatic identified resume under the guarded transaction. The stop remains authoritative, with no continuation edge, driver arm or blocked RESUME obligation. Focused continuation passed 9, the selected graph suite 175, and graph qualification 8 timing + 63 other cases. Final `make test` passed 7,632 with 5 skipped and UI 504; `make test-slow` passed 578 with 1 skipped. R3/R5/F6 are revalidated; R8/F8 await normal commit hooks and the required fresh Astra Medium review.",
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
            "Task-V gates and the late Astra-triggered correction rounds pass. Normal commit hooks\n"
            "and the required fresh Astra Medium full-target review remain pending.",
        ),
        (
            "Final task-V gates, revision, hooks, and fresh Astra review remain pending.",
            "Task-V gates and the late Astra-triggered correction rounds pass. Normal commit hooks\n"
            "and the required fresh Astra Medium full-target review remain pending.",
        ),
        (
            "- Final task-V gate: 7,630 passed/5 skipped; graph qualification 8 timing + 61 other cases; UI 504.",
            "- Final task-V gate: 7,632 passed/5 skipped; graph qualification 8 timing + 63 other cases; UI 504.",
        ),
        (
            "- The pending-intent atomicity correction adds real-SQLite queued-CANCEL plus accepted PAUSE/CANCEL races at an unchanged graph position. Focused continuation acceptance passes 9 cases; each preserves the stop, emits no automatic resume edge, performs no driver arm, and resolves the stale RESUME without a blocked obligation. The graph lifecycle/continuation/product superset passes 328, graph qualification passes 8 timing + 63 other cases, the product probe retains paused/manual_pause, and static architecture checks pass. Independent validation remains pending.",
            "- The pending-intent atomicity correction passed independent validation. Deterministic real-SQLite barriers prove an accepted or queued PAUSE or CANCEL at an unchanged graph head mechanically prevents automatic identified resume under the guarded transaction. Focused continuation passes 9, the selected graph suite 175, and graph qualification 8 timing + 63 other cases; the stop remains authoritative with no automatic resume edge, driver arm or blocked RESUME obligation. R3/R5/F6 are revalidated; R8/F8 await normal commit hooks and the required fresh Astra Medium review.",
        ),
        (
            "- `make test`: **7,630 passed, 5 skipped; graph qualification 8+61; UI 504**",
            "- `make test`: **7,632 passed, 5 skipped; graph qualification 8+63; UI 504**",
        ),
        (
            "- pre-position correction validation: **continuation 7; graph superset 367; product 60; qualification 8+61; probe/static passed**",
            "- lifecycle-intent correction validation: **independent validation passed; continuation 9; selected graph suite 175; qualification 8+63; real-SQLite unchanged-head PAUSE/CANCEL barriers; probe/static passed**",
        ),
        (
            "Task-V gates and the late Astra-triggered correction rounds pass. Exact final revision,\n"
            "normal hooks, and the next fresh Astra Medium full-target review remain pending.",
            "Task-V gates and the late Astra-triggered correction rounds pass. Normal commit hooks\n"
            "and the required fresh Astra Medium full-target review remain pending.",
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


if __name__ == "__main__":
    main()
