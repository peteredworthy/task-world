#!/usr/bin/env python3
"""Refresh repeated transition-completion status and cross-document links.

The replacements are intentionally exact: an unexpected pre-completion shape
fails rather than silently editing the wrong prose. A completed replacement is
accepted unchanged, making the script safe to rerun after formatting.
"""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
COMPLETION_REPLACEMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "docs/reviews/centralize-transition-decisions-ledger.md": (
        (
            "Normal commit hooks and final Astra Medium review are pending. Older gate",
            "Implementation commit `c900aba652d9a02a83aaa89b519ccf3f850dc84c` passed every normal commit hook, and the fresh Astra Medium full-spec review returned ACCEPTED with no R1–R8/F1–F8 or P/M/G/O/A/V implementation gaps. Older gate",
        ),
        (
            "| R8 / F8 | The canonical `events_v2.position` correction passed independent validation and corrected-tree gates pass: `make test` Python 7,633 passed/5 skipped/1 warning; graph qualification 8+63; UI 504; `make test-slow` 578 passed/1 skipped. | implemented-unproven only for normal commit hooks and the final Astra Medium review. |",
            "| R8 / F8 | Implementation commit `c900aba652d9a02a83aaa89b519ccf3f850dc84c` passed all normal hooks. Fresh Astra Medium full-spec review ACCEPTED the result with no R1–R8/F1–F8 or P/M/G/O/A/V gaps; independent evidence passed 95, 584, 72, safety 21, UI 49, all five probes, deterministic lifecycle and atomic rollback. | validated — complete; no remaining implementation gap. |",
        ),
        (
            "The handoff and older gap-finder rows are historical evidence, not current status. The\ncorrected-tree full gates pass; normal commit hooks and final Astra Medium review remain pending.",
            "The handoff and older gap-finder rows are historical evidence, not current status. The\ncorrected tree, normal hooks, and fresh Astra Medium full-spec review all pass at implementation commit `c900aba652d9a02a83aaa89b519ccf3f850dc84c`.",
        ),
        (
            "`make test-slow` passes 578/1 skipped. Normal commit hooks and final Astra review remain pending.",
            "`make test-slow` passes 578/1 skipped. Commit hooks and the fresh Astra Medium full-spec review pass.",
        ),
        (
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the canonical-position correction received real-SQLite counterexamples and independent validation. | The focused 12 and broader 29 mechanically prove all seven correction criteria. | Corrected-tree `make test`: Python 7,633/5 skipped/1 warning, graph 8+63, UI 504; `make test-slow`: 578/1 skipped; static checks pass. | implemented-unproven | Normal commit hooks and the final Astra Medium review remain. |",
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the canonical-position correction received real-SQLite counterexamples and independent validation. | Focused 12/broader 29 and fresh Astra sets 95/584/72, safety 21, UI 49, five probes, deterministic lifecycle and atomic rollback pass. | Commit `c900aba652d9a02a83aaa89b519ccf3f850dc84c` passed all normal hooks, including pytest and UI; enum drift was not applicable. | validated | None identified. |",
        ),
        (
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners and independently validated canonical-position correction. | Focused 12, broader 29, rollback, ordering, registration and replay/compatibility criteria pass. | Corrected-tree `make test` Python 7,633/5 skipped/1 warning, graph 8+63, UI 504; slow 578/1 skipped; static checks pass. | implemented-unproven | Normal commit hooks and the final Astra Medium review remain. |",
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners and independently validated canonical-position correction. | Fresh Astra full-spec review and all product/probe/rollback evidence pass with no R1–R8/F1–F8 or P/M/G/O/A/V gaps. | Commit `c900aba652d9a02a83aaa89b519ccf3f850dc84c` passed all normal hooks and final gates. | validated | None identified. |",
        ),
        (
            "## Baseline and evidence log\n\n- 2026-09-26 pending-intent atomicity correction:",
            "## Baseline and evidence log\n\n- 2026-09-26 final completion: implementation commit `c900aba652d9a02a83aaa89b519ccf3f850dc84c` passed normal hooks for Ruff check/format, secrets, Pyright, graph projection/lifecycle, transition ownership, pytest, module imports, signal routing and UI; enum drift was not applicable. Fresh Astra Medium full-spec verdict: ACCEPTED, with no R1–R8/F1–F8 or P/M/G/O/A/V implementation gaps. Independent evidence passed 95, 584, 72, safety 21, UI 49, all five probes, deterministic lifecycle and atomic rollback. R8/F8 are validated and the implementation is complete.\n- 2026-09-26 pending-intent atomicity correction:",
        ),
    ),
    "docs/reviews/transition-integration-evidence/README.md": (
        (
            "and slow gates now pass; normal commit hooks and the final Astra Medium review remain pending.",
            "and slow gates pass at implementation commit `c900aba652d9a02a83aaa89b519ccf3f850dc84c`; all normal commit hooks and the fresh Astra Medium full-spec review pass.",
        ),
        (
            "- All listed earlier production probes, deterministic lifecycle, static checks, architecture checks and the delegation boundary pass. Corrected-tree full gates pass; normal commit hooks and the final Astra Medium review remain pending.",
            "- All listed production probes, deterministic lifecycle, static/architecture checks and the delegation boundary pass. Fresh Astra independent evidence passed 95, 584, 72, safety 21, UI 49, all five probes, deterministic lifecycle and atomic rollback; verdict ACCEPTED with no R1–R8/F1–F8 or P/M/G/O/A/V gaps.",
        ),
        (
            "- exact source revision: **pending**\n- implementation commit `a94803a91`: **superseded by the current uncommitted pre-position correction**",
            "- implementation commit: **`c900aba652d9a02a83aaa89b519ccf3f850dc84c`**",
        ),
        (
            "- normal commit hooks: **pending**",
            "- normal commit hooks: **passed — Ruff check/format, secrets, Pyright, graph projection/lifecycle, transition ownership, pytest, module imports, signal routing and UI; enum drift N/A**",
        ),
        (
            "- final Astra Medium full-target review after the canonical-position correction: **pending**",
            "- fresh Astra Medium full-spec verdict: **ACCEPTED — no R1–R8/F1–F8 or P/M/G/O/A/V implementation gaps; independent 95, 584, 72, safety 21, UI 49, all five probes, deterministic lifecycle and atomic rollback passed**",
        ),
        (
            "The current final-source counts above supersede it. Do not infer a commit or\nfinal revision from these uncommitted results.",
            "The current final-source counts above supersede it. The exact implementation commit and completed review evidence are recorded above.",
        ),
        (
            "commands and counts are recorded in the ledger; final task-V gates and fresh\ncorrection validation are recorded below; the next fresh review remains pending.",
            "commands and counts are recorded in the ledger; final task-V gates, commit hooks,\nand the accepted fresh Astra Medium full-spec review are recorded below.",
        ),
    ),
}
FINAL_GATE_PRE_REPLACEMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "docs/reviews/centralize-transition-decisions-ledger.md": (
        (
            "tasks P/M/G/O/A and the independently validated correction rounds are integrated. The\n"
            "full default and slow gates, normal commit hooks, and final Astra Medium review are pending.",
            "tasks P/M/G/O/A and the independently validated correction rounds are integrated. The\n"
            "corrected-tree full gates pass: Python 7,633/5 skipped/1 warning, graph qualification\n"
            "8+63, UI 504, and slow 578/1 skipped. Normal commit hooks and final Astra Medium review are pending.",
        ),
        (
            "The handoff and older gap-finder rows are historical evidence, not current status. The\n"
            "full default and slow gates, normal commit hooks, and final Astra Medium review remain pending.",
            "The handoff and older gap-finder rows are historical evidence, not current status. The\n"
            "corrected-tree full gates pass; normal commit hooks and final Astra Medium review remain pending.",
        ),
        (
            "| R8 / F8 | The canonical `events_v2.position` correction passed independent validation; the previous full-gate counts are retained below as historical evidence only. | implemented-unproven — full default and slow gates, normal commit hooks, and the final Astra Medium review are pending on the corrected tree. |",
            "| R8 / F8 | The canonical `events_v2.position` correction passed independent validation and corrected-tree gates pass: `make test` Python 7,633 passed/5 skipped/1 warning; graph qualification 8+63; UI 504; `make test-slow` 578 passed/1 skipped. | implemented-unproven only for normal commit hooks and the final Astra Medium review. |",
        ),
        (
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the canonical-position correction received real-SQLite counterexamples and independent validation. | The focused 12 and broader 29 mechanically prove all seven correction criteria. | Corrected-tree Ruff, Pyright, ownership, module-import and diff checks pass; prior full-gate counts are historical. | implemented-unproven | Full default and slow gates, normal commit hooks and the final Astra Medium review remain. |",
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the canonical-position correction received real-SQLite counterexamples and independent validation. | The focused 12 and broader 29 mechanically prove all seven correction criteria. | Corrected-tree `make test`: Python 7,633/5 skipped/1 warning, graph 8+63, UI 504; `make test-slow`: 578/1 skipped; static checks pass. | implemented-unproven | Normal commit hooks and the final Astra Medium review remain. |",
        ),
        (
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners and independently validated canonical-position correction. | Focused 12, broader 29, rollback, ordering, registration and replay/compatibility criteria pass. | Corrected-tree static checks and refactor-script idempotence pass; prior full-gate counts are historical. | implemented-unproven | Full default and slow gates, normal commit hooks and the final Astra Medium review remain. |",
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners and independently validated canonical-position correction. | Focused 12, broader 29, rollback, ordering, registration and replay/compatibility criteria pass. | Corrected-tree `make test` Python 7,633/5 skipped/1 warning, graph 8+63, UI 504; slow 578/1 skipped; static checks pass. | implemented-unproven | Normal commit hooks and the final Astra Medium review remain. |",
        ),
        (
            "`scripts/refactor_manual_skip_identity_dependency.py` is idempotent. Full default and\n"
            "slow gates plus the final Astra Medium review remain pending.",
            "`scripts/refactor_manual_skip_identity_dependency.py` is idempotent. Corrected-tree\n"
            "`make test` passes Python 7,633/5 skipped/1 warning, graph 8+63 and UI 504;\n"
            "`make test-slow` passes 578/1 skipped. Normal commit hooks and final Astra review remain pending.",
        ),
        (
            "`make test-slow` passes 578/1 skipped. Normal hooks and final Astra review remain pending.",
            "`make test-slow` passes 578/1 skipped. Normal commit hooks and final Astra review remain pending.",
        ),
    ),
    "docs/reviews/transition-integration-evidence/README.md": (
        (
            "The canonical `events_v2.position` correction passed independent validation. Full default\n"
            "and slow gates, normal commit hooks, and the final Astra Medium review remain pending.",
            "The canonical `events_v2.position` correction passed independent validation. Full default\n"
            "and slow gates now pass; normal commit hooks and the final Astra Medium review remain pending.",
        ),
        (
            "- prior full-gate evidence: **7,632 passed, 5 skipped; graph qualification 8+63; UI 504; slow 578 passed, 1 skipped** — historical for the pre-correction tree\n"
            "- corrected-tree full default and slow gates: **pending**",
            "- prior full-gate evidence: **7,632 passed, 5 skipped; graph qualification 8+63; UI 504; slow 578 passed, 1 skipped** — historical for the pre-correction tree\n"
            "- corrected-tree `make test`: **Python 7,633 passed, 5 skipped, 1 warning; graph qualification 8+63; UI 504**\n"
            "- corrected-tree `make test-slow`: **578 passed, 1 skipped**",
        ),
        (
            "- All listed earlier production probes, deterministic lifecycle, static checks, architecture checks and the delegation boundary pass. Full default and slow gates plus the final Astra Medium review remain pending on the corrected tree.",
            "- All listed earlier production probes, deterministic lifecycle, static checks, architecture checks and the delegation boundary pass. Corrected-tree full gates pass; normal commit hooks and the final Astra Medium review remain pending.",
        ),
        (
            "commands and counts are recorded in the ledger; final task-V gates and fresh\ncorrection validation are recorded below; the next fresh review remains pending.",
            "commands and counts are recorded in the ledger; final task-V gates, commit hooks,\nand the accepted fresh Astra Medium full-spec review are recorded below.",
        ),
    ),
}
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
            "tasks P/M/G/O/A and the independently validated correction rounds are integrated. The\n"
            "corrected-tree full gates pass: Python 7,633/5 skipped/1 warning, graph qualification\n"
            "8+63, UI 504, and slow 578/1 skipped. Normal commit hooks and final Astra Medium review are pending.",
        ),
        (
            "A known gap\nis not an accepted defect: P/M/G/O/A are the named work remaining for completion.",
            "The handoff and older gap-finder rows are historical evidence, not current status. The\n"
            "corrected-tree full gates pass; normal commit hooks and final Astra Medium review remain pending.",
        ),
        (
            "tasks P/M/G/O/A are integrated; task V final gates and fresh review remain pending.",
            "tasks P/M/G/O/A and the independently validated correction rounds are integrated. The\n"
            "corrected-tree full gates pass: Python 7,633/5 skipped/1 warning, graph qualification\n"
            "8+63, UI 504, and slow 578/1 skipped. Normal commit hooks and final Astra Medium review are pending.",
        ),
        (
            "The handoff is historical evidence, not the current task list. Final gate and fresh-review\n"
            "results remain pending and must be recorded here before declaring R1–R8/F1–F8 complete.",
            "The handoff and older gap-finder rows are historical evidence, not current status. The\n"
            "corrected-tree full gates pass; normal commit hooks and final Astra Medium review remain pending.",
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
            "| R8 / F8 | The canonical `events_v2.position` correction passed independent validation and corrected-tree gates pass: `make test` Python 7,633 passed/5 skipped/1 warning; graph qualification 8+63; UI 504; `make test-slow` 578 passed/1 skipped. | implemented-unproven only for normal commit hooks and the final Astra Medium review. |",
        ),
        (
            "| R5 | Graph kernel owns graph; legacy owns legacy. Preserve retention, resume config, diagnostics, reopen, pending stop, quiescence and accepted-tree finalization. Resource facts cannot become lifecycle authority. | Graph command/kernel, identified obligations and public lifecycle view remain separate from guarded legacy policy; continuation retries validate canonical position and identity. | Mixed-mode, stale-row, late clarification race, shutdown/quiescence and finalization paths pass through canonical readback. | Graph correction set 32, qualification 8+61 and the 578-case slow gate pass. | validated | None identified. |",
            "| R5 | Graph kernel owns graph; legacy owns legacy. Preserve retention, resume config, diagnostics, reopen, pending stop, quiescence and accepted-tree finalization. Resource facts cannot become lifecycle authority. | Graph command/kernel, identified obligations and public lifecycle view remain separate from guarded legacy policy; continuation retries validate canonical position, identity and pending lifecycle intent inside the guarded transaction. | Real-SQLite unchanged-head PAUSE/CANCEL races, mixed-mode, stale-row, shutdown/quiescence and finalization paths pass through canonical readback. | Continuation 9, selected graph 175, qualification 8+63 and the 578-case slow gate pass. | validated | None identified. |",
        ),
        (
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the late Astra-triggered graph race and terminal early-return gaps received fresh counterexamples and independent validation. | All product probes and deterministic lifecycle pass. | `make test`: 7,630 passed/5 skipped, graph 8+61, UI 504; `make test-slow`: 578 passed/1 skipped; all static/architecture/delegation checks pass. | implemented-unproven | Normal commit hooks, exact final revision and the next fresh Astra Medium full-target review remain. |",
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the canonical-position correction received real-SQLite counterexamples and independent validation. | The focused 12 and broader 29 mechanically prove all seven correction criteria. | Corrected-tree `make test`: Python 7,633/5 skipped/1 warning, graph 8+63, UI 504; `make test-slow`: 578/1 skipped; static checks pass. | implemented-unproven | Normal commit hooks and the final Astra Medium review remain. |",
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
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners and independently validated canonical-position correction. | Focused 12, broader 29, rollback, ordering, registration and replay/compatibility criteria pass. | Corrected-tree `make test` Python 7,633/5 skipped/1 warning, graph 8+63, UI 504; slow 578/1 skipped; static checks pass. | implemented-unproven | Normal commit hooks and the final Astra Medium review remain. |",
        ),
        (
            "tasks P/M/G/O/A and the task-V gate/correction rounds are integrated; only normal hooks,\n"
            "the exact final revision, and the next fresh Astra Medium full-target review remain pending.",
            "tasks P/M/G/O/A and the independently validated correction rounds are integrated. The\n"
            "corrected-tree full gates pass: Python 7,633/5 skipped/1 warning, graph qualification\n"
            "8+63, UI 504, and slow 578/1 skipped. Normal commit hooks and final Astra Medium review are pending.",
        ),
        (
            "hooks, exact final revision, and the next fresh Astra Medium review remain pending.",
            "corrected-tree full gates pass; normal commit hooks and final Astra Medium review remain pending.",
        ),
        (
            "- 2026-09-26 pending-intent atomicity Builder: deterministic real-SQLite acceptance-barrier cases inserted accepted PAUSE and CANCEL obligations after the final continuation evidence read while proving the graph head did not move. The graph controller now derives and rechecks pending-stop evidence under its `BEGIN IMMEDIATE` transaction for identified automatic resumes, and the graph kernel rejects that edge. Both stops eventually apply; the stale RESUME resolves as an applied no-op, with no continuation edge or driver arm. Existing queued-CANCEL coverage and the complete continuation acceptance file pass 9 cases; the graph lifecycle/continuation/product superset passes 328, graph qualification passes 8 timing + 63 other cases, the graph product probe retains paused/manual_pause, and graph lifecycle, signal routing, transition ownership and module-import checks pass. Independent verification remains pending.",
            "- 2026-09-26 pending-intent atomicity correction: independent validation passed. Deterministic real-SQLite barriers prove an accepted or queued PAUSE or CANCEL at an unchanged graph head mechanically prevents automatic identified resume under the guarded transaction. The stop remains authoritative, with no continuation edge, driver arm or blocked RESUME obligation. Focused continuation passed 9, the selected graph suite 175, and graph qualification 8 timing + 63 other cases. Final `make test` passed 7,632 with 5 skipped and UI 504; `make test-slow` passed 578 with 1 skipped. R3/R5/F6 are revalidated; R8/F8 await normal commit hooks and the required fresh Astra Medium review.",
        ),
        (
            "tasks P/M/G/O/A and the task-V gate/correction rounds are integrated; only normal commit\n"
            "hooks and the required fresh Astra Medium full-target review remain pending.",
            "tasks P/M/G/O/A and the independently validated correction rounds are integrated. The\n"
            "corrected-tree full gates pass: Python 7,633/5 skipped/1 warning, graph qualification\n"
            "8+63, UI 504, and slow 578/1 skipped. Normal commit hooks and final Astra Medium review are pending.",
        ),
        (
            "| R1,R2,R4 / F4,F5 | The ownership inventory maps every scoped fact, producer, removed path and retained exception. Pure task/progression/run policies own exact accepted facts; conditional tracker snapshots, manual-skip continuation identity and shared completion/request predicates eliminate caller reconstruction. A follow-up correction now identifies every accepted manual-skip episode by the canonical persisted `StepSkipped` event position allocated inside the append transaction, including revisits to the same gate at an identical explicit timestamp. | implemented-unproven for the canonical-position follow-up — its production-boundary counterexample and focused checks pass, but independent validation is still required. |",
            "| R1,R2,R4 / F4,F5 | The ownership inventory maps every scoped fact, producer, removed path and retained exception. Pure task/progression/run policies own exact accepted facts; conditional tracker snapshots, manual-skip continuation identity and shared completion/request predicates eliminate caller reconstruction. Every accepted manual-skip episode is identified by the canonical persisted `events_v2.position` allocated inside the append transaction, including revisits to the same gate at an identical explicit timestamp. | validated — all seven canonical-position criteria passed independent validation: focused 12, broader 29, real-SQLite rollback, strict same-timestamp ordering, exact old/current registration behavior, replay/compatibility, and static/script checks. |",
        ),
        (
            "| R8 / F8 | Product probes, deterministic lifecycle, bounded independent validations and final repository gates pass. `make test`: 7,632 passed/5 skipped; graph qualification 8+63; UI 504. `make test-slow`: 578 passed/1 skipped. | implemented-unproven only for normal commit hooks and the required fresh Astra Medium full-target review. |",
            "| R8 / F8 | The canonical `events_v2.position` correction passed independent validation and corrected-tree gates pass: `make test` Python 7,633 passed/5 skipped/1 warning; graph qualification 8+63; UI 504; `make test-slow` 578 passed/1 skipped. | implemented-unproven only for normal commit hooks and the final Astra Medium review. |",
        ),
        (
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the late lifecycle-intent race received real-SQLite counterexamples and independent validation. | All product probes and deterministic lifecycle pass. | `make test`: 7,632 passed/5 skipped, graph 8+63, UI 504; `make test-slow`: 578 passed/1 skipped; all static/architecture/delegation checks pass. | implemented-unproven | Normal commit hooks and the required fresh Astra Medium full-target review remain. |",
            "| R8 | Counterexamples precede behavior changes. Independently prove REST/CLI/readback, gate, monitor loss, progression/recovery, terminal rejection, duplicates, stale/concurrent requests in one disposable graph/legacy app. Run full/slow/static/architecture gates and hooks. | Every correction round used identical Builder/Validator criteria; the canonical-position correction received real-SQLite counterexamples and independent validation. | The focused 12 and broader 29 mechanically prove all seven correction criteria. | Corrected-tree `make test`: Python 7,633/5 skipped/1 warning, graph 8+63, UI 504; `make test-slow`: 578/1 skipped; static checks pass. | implemented-unproven | Normal commit hooks and the final Astra Medium review remain. |",
        ),
        (
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners, corrections and proof. | All probes, deterministic lifecycle and independent correction validations pass. | `make test` 7,632/5 skipped, graph 8+63, UI 504; `make test-slow` 578/1 skipped; static/architecture/delegation pass. | implemented-unproven | Normal commit hooks and the required fresh Astra Medium full-target review remain. |",
            "| F8 / R1–R8 | Current ownership/transition and removed-path/exception inventory; exact counterexamples/results/commands/revisions per row; full gates and fresh independent review. | Ownership/architecture/evidence docs reflect final owners and independently validated canonical-position correction. | Focused 12, broader 29, rollback, ordering, registration and replay/compatibility criteria pass. | Corrected-tree `make test` Python 7,633/5 skipped/1 warning, graph 8+63, UI 504; slow 578/1 skipped; static checks pass. | implemented-unproven | Normal commit hooks and the final Astra Medium review remain. |",
        ),
        (
            "The handoff and older gap-finder rows are historical evidence, not current status. Normal\n"
            "commit hooks and the required fresh Astra Medium review remain pending.",
            "The handoff and older gap-finder rows are historical evidence, not current status. The\n"
            "corrected-tree full gates pass; normal commit hooks and final Astra Medium review remain pending.",
        ),
        (
            "The 2026-09-26 manual-skip identity follow-up is deliberately not marked\n"
            "validated. Its real disposable-SQLite counterexample uses the production\n"
            "handler twice for two visits to the same gate with the same explicit timestamp,\n"
            "then dispatches the queued signals separately: the older identity creates no\n"
            "workflow registration, while the current identity rearms exactly once. Stored\n"
            "event replay preserves both strictly ordered positions and derives the same\n"
            "identities. The counterexample failed before the correction because both\n"
            "timestamp-derived SHA-256 inputs were identical; it now passes with\n"
            "`event-position:<position>` identities returned by the canonical SQLite append.\n"
            "The skip append, lifecycle append, continuation construction and signal enqueue\n"
            "share the route's one session transaction; only\n"
            "`apply_manual_skip_continuation` commits it, so an exception before that commit\n"
            "rolls the accepted skip and its continuation back together. Historical events\n"
            "that already carry `accepted_progression_id` retain that value; events without\n"
            "it derive their identity from their persisted position. The idempotent\n"
            "`scripts/refactor_manual_skip_identity_dependency.py` performed the\n"
            "cross-location dependency change. Focused manual-skip, policy, event,\n"
            "replay, projector and ownership suites pass 645 tests; Ruff, scoped Pyright,\n"
            "the transition-ownership checker and the public-module-import checker pass.\n"
            "Independent verification against the unchanged acceptance criteria remains the\n"
            "next step.",
            "The 2026-09-26 canonical-position follow-up is validated against all seven unchanged\n"
            "criteria. Focused validation passed 12 and the broader selected suite passed 29. A\n"
            "real disposable-SQLite rollback probe proves the skip, lifecycle append, continuation\n"
            "and signal enqueue roll back together. Two visits at the same explicit timestamp receive\n"
            "strictly ordered `events_v2.position` identities; dispatching the old signal creates no\n"
            "registration and dispatching the current signal creates exactly one. Persisted replay\n"
            "preserves both identities, while historical events with embedded identities retain them\n"
            "and events without one derive it from persisted position. Ruff, Pyright, transition\n"
            "ownership, public-module imports and diff checks pass, and\n"
            "`scripts/refactor_manual_skip_identity_dependency.py` is idempotent. Corrected-tree\n"
            "`make test` passes Python 7,633/5 skipped/1 warning, graph 8+63 and UI 504;\n"
            "`make test-slow` passes 578/1 skipped. Normal commit hooks and final Astra review remain pending.",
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
            "The canonical `events_v2.position` correction passed independent validation. Full default\n"
            "and slow gates now pass; normal commit hooks and the final Astra Medium review remain pending.",
        ),
        (
            "Final task-V gates, revision, hooks, and fresh Astra review remain pending.",
            "The canonical `events_v2.position` correction passed independent validation. Full default\n"
            "and slow gates now pass; normal commit hooks and the final Astra Medium review remain pending.",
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
            "- prior full-gate evidence: **7,632 passed, 5 skipped; graph qualification 8+63; UI 504; slow 578 passed, 1 skipped** — historical for the pre-correction tree\n"
            "- corrected-tree `make test`: **Python 7,633 passed, 5 skipped, 1 warning; graph qualification 8+63; UI 504**\n"
            "- corrected-tree `make test-slow`: **578 passed, 1 skipped**",
        ),
        (
            "- pre-position correction validation: **continuation 7; graph superset 367; product 60; qualification 8+61; probe/static passed**",
            "- lifecycle-intent correction validation: **independent validation passed; continuation 9; selected graph suite 175; qualification 8+63; real-SQLite unchanged-head PAUSE/CANCEL barriers; probe/static passed**",
        ),
        (
            "Task-V gates and the late Astra-triggered correction rounds pass. Exact final revision,\n"
            "normal hooks, and the next fresh Astra Medium full-target review remain pending.",
            "The canonical `events_v2.position` correction passed independent validation. Full default\n"
            "and slow gates now pass; normal commit hooks and the final Astra Medium review remain pending.",
        ),
        (
            "Task-V gates and the late Astra-triggered correction rounds pass. Normal commit hooks\n"
            "and the required fresh Astra Medium full-target review remain pending.",
            "The canonical `events_v2.position` correction passed independent validation. Full default\n"
            "and slow gates now pass; normal commit hooks and the final Astra Medium review remain pending.",
        ),
        (
            "- All listed production probes, deterministic lifecycle, static checks, architecture checks and the delegation boundary pass.",
            "- The canonical `events_v2.position` correction is independently VALIDATED against all seven criteria: focused 12; broader 29; real-SQLite rollback; strictly ordered identities at the same timestamp; old signal creates no registration and current signal exactly one; persisted replay plus historical embedded/absent compatibility; Ruff, Pyright, ownership, module-import and diff checks with an idempotent refactor script.\n"
            "- All listed earlier production probes, deterministic lifecycle, static checks, architecture checks and the delegation boundary pass. Corrected-tree full gates pass; normal commit hooks and the final Astra Medium review remain pending.",
        ),
        (
            "- `make test`: **7,632 passed, 5 skipped; graph qualification 8+63; UI 504**\n"
            "- `make test-slow`: **578 passed, 1 skipped**",
            "- prior full-gate evidence: **7,632 passed, 5 skipped; graph qualification 8+63; UI 504; slow 578 passed, 1 skipped** — historical for the pre-correction tree\n"
            "- corrected-tree `make test`: **Python 7,633 passed, 5 skipped, 1 warning; graph qualification 8+63; UI 504**\n"
            "- corrected-tree `make test-slow`: **578 passed, 1 skipped**",
        ),
        (
            "- next fresh Astra Medium full-target review after the late corrections: **pending**",
            "- final Astra Medium full-target review after the canonical-position correction: **pending**",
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
    for relative, replacements in COMPLETION_REPLACEMENTS.items():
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
