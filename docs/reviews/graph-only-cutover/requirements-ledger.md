# Graph-only persistence cutover requirements ledger

## Restore safety follow-up — 2026-10-28

Post-reset verification found that `db restore-backup` could report success while
retaining a crashed target's WAL data. The bounded follow-up now refuses source
or target SQLite recovery companions, unsafe file aliases and targets occupying
the backup's recovery-companion paths. It validates metadata before replacement
and preserves all recovery files on refusal. Safe fresh and closed existing
targets still restore the exact supported backup. All writers must remain
stopped during this offline operation.

Two fresh Builder/Validator passes closed the reproduced failures. Independent
validation passed 56 external CLI scenarios and 76 focused tests. The final
foreground gate passed **6,488 Python tests / 5 skipped**, **220 graph qualification
tests**, and **516 UI tests**, with all static and architecture checks passing.
A clarification test's transient-task scheduling race was corrected using real
Event synchronization while preserving every lifecycle assertion; runtime
behavior was unchanged. The [follow-up ledger](restore-sidecar-ledger.json)
records red/green evidence, independent review, delivery and preservation checks.
Recovery instructions are in [storage and recovery](storage-and-recovery.md).

Target: one supported graph execution/storage model. Unsupported history must fail before serving or partially importing state. Source worktree: `/Users/peter/code/task-world/worktrees/graph-only-cutover`, branch `codex/graph-only-cutover`. The main checkout's 3,910-file source overlay was preserved before implementation, including uncommitted fleet work; manifest: `/private/tmp/graph-only-source-overlay.json`. No Git operation ran in the main checkout. No paid model transport is authorized or used.

| ID | Behavior and acceptance criteria | Implementation | Independent product proof | Regression evidence | Status / remaining gap |
|---|---|---|---|---|---|
| G1 | Graph-only creation/configuration; reject stale modes and aliases without normalization; no runtime/UI discriminator. | Graph-only API/routine/global guards; mode removed from domain, SQL, responses, CLI and UI. | Real HTTP legacy/nested legacy requests422; real restore CLI rejects embedded legacy metadata. | Surface red counterexamples; API/config/CLI/UI refusal cases. | Validated. |
| G2 | Explicit supported database format/schema/semantic metadata; refuse old or malformed stores before normal/maintenance serving; valid drafts remain usable. | `db/format.py`, complete model registration, version1 and exact table/column/event/metadata validation. | Fresh-process init/reopen includes22 tables/3 factory agents; valid draft200; historical and current poisoned stores refuse normal and maintenance startup. | Schema/startup/metadata/backup refusal cases; unsupported backup leaves target hash unchanged. | Validated. |
| G3 | Strict atomic journal/import boundary including all segments and current envelopes; retain supported graph recovery. | Version1 records; semantic event validation; staged import/savepoint; validated SQL restore/rebuild. | Seven invalid segmented imports exit1 and leave0 runs/0 events, including caught-error+commit;90-record CLI restore and normal background recovery preserve completed200/pending[]/running0. | Storage/bootstrap/outbox/durability/diagnostic regressions. | Validated. |
| G4 | Remove legacy retirement/snapshot/replay/tables/events/guesses; retain separately live graph contracts. | Blacklist/predicates, legacy snapshots/replay, clarification tables, obsolete events/signals/UI/reset helpers, stored cursor/tracker and dead row-status queries removed. | Former retirement ID ordinary draft200; fresh SQL lacks mode/cursor/tracker; public detail/digest derive graph cursor1. | Deletion audit, replacement contracts, architecture boundaries. | Validated. |
| G5 | Graph-owned lifecycle/decisions/finalization/recovery and explicit runner replacement; damaged current history unavailable across detail/actions/trace. | Graph owners preserved; contiguity/evidence checks; baseline-only draft distinguished from completed finalization receipt. | API create201→real worktree preparation→start202→scripted worker/verifier completed200, one applied/zero blocked obligations. Chrome clarification retained; deferred approval pending, human-authorized approval resolved. Erased history503/unknown. | Lifecycle/decisions/diagnostics/corruption tests; documented CLI regression. | Validated. |
| G6 | Preserve fleet all-history search, composed filters, pagination/URL/counts and uncertainty. | Existing fleet source retained; canonical graph readback and explicit unknown attention. | Live60-run fleet:59 valid details200, deliberately corrupt detail503; filters52 matches; Chrome50→2 pagination preserves URL; restored fleet60/60 details200, running3, resolved decisions. | UI fleet/backend request contract and graph identity/readback tests. | Validated. |
| G7 | Accurate storage/refusal/reset/recovery docs and architecture guidance; justify retained contracts. | AGENTS/architecture, storage procedure and retained-contracts inventory updated. | Independent source/deletion/procedure audit; actual path discovery matches procedure. | Boundary/static checks; final validator report. | Validated; actual reset outcome tracked in G8. |
| G8 | Complete verified recoverable backup; remove all old active inputs; initialize/restart normally; preserve repos/routines/worktrees/config/secrets/auth; actual empty dashboard and post-reset disposable graph proof. | Manifest-backed backup/quarantine completed; validated source applied; normal app started and restarted. | Actual API and Chrome empty after restart, complete0 counts/old ID404; post-reset CLI completed7 scripted phases, exact file/all checks/quiescence. | All179 file hashes verified; backup SQLite integrityok; protected hashes/inventories unchanged; independent scope/API/UI review. | Validated; [actual reset report](actual-reset.md). |

## Baseline and behavioral corrections

Baseline on the preserved source: **6,495 Python passed / 5 skipped**, graph qualification **8 serial +187 parallel passed**, **525 existing UI tests passed**, UI lint/typecheck passed. `/private/tmp/graph-only-baseline.log`. The sole extra UI failure was the newly added graph-only acceptance counterexample (526 total), which observed the legacy choice. API legacy creation also returned201 before the fix. No unexplained baseline failures.

Independent validation exposed three concrete gaps, each corrected with red counterexamples and another validation pass: nested legacy metadata inside a current journal envelope; unsupported materialized metadata despite valid canonical creation; and initial accepted-tree baseline falsely treated as erased-history evidence. Trace also returned200 for three corrupt-history cases before its row-status guess was removed. Current corruption remains503/unknown; valid uninitialized drafts remain200.

Strict runner diagnostics retain immutable JSON tuple roundtrips. Production metadata writes use canonical commands/events; query-only fixture variation is confined to `tests/run_metadata_fixtures.py`. Public step cursors are graph-derived after deletion of obsolete persisted fields.

The documented no-model CLI's outer60-second timeout cancelled a healthy scripted graph lifecycle. A direct run completed in127.74s. The focused CLI regression first reproduced TimeoutError, exit2; the corrected total300-second bound covers its existing internal240-second outcome budget and setup/cleanup. CLI green and independent product proof pass; no runtime/runner module changed.

## Independent evidence and retained contracts

- [HTTP/Chrome and recovery proof](independent-validation.md): real API, filtering/pagination, clarification, deferred/resolved approval, segmented restore, restart and clean first start. The human's `approve` authorized the exact disposable browser action following auto-review denial; it succeeded. No permission remains pending.
- [Storage corrections](correction-validation.md): fresh-process schema, atomic CLI/bootstrap refusal, normal/maintenance startup, backup target preservation, runner diagnostics and materialized-row refusal.
- [Metadata/availability correction](projection-boundary-builder.md), [dead-storage deletion](dead-storage-builder.md), and surface/persistence/contract reports preserve exact red/green evidence.
- [Retained contracts](retained-contracts.md): graph interaction protocol named `legacy`, graph receipt/cache/usage encodings, explicit retired-runner replacement and worktree ownership. None enables legacy execution.
- [Storage and recovery procedure](storage-and-recovery.md): refusal, complete segmented backups and fresh supported recovery without migrations or automatic reset.

## Final checks and reset

Final foreground `make test` exited0 on the complete source: **6,427 Python passed /5 skipped**, **213 graph qualification passed** (8 serial+205 parallel), **516 UI tests passed**, UI lint/typecheck passed. Log: `/private/tmp/graph-only-final-gate-atomic.log`. Whole-tree Ruff/formatting and Pyright pass (0 errors/warnings); graph projection, graph lifecycle, transition ownership, module imports, signal routing, enum drift and whitespace checks pass. No check was bypassed.

[Final independent validation](final-validation.md) proves the completed target. The shared atomic integrity/owner read preserves availability when a real concurrent writer commits4→5 between observer points. All16 public views reject four damaged-history variants before/after normal startup, including retained archival target evidence; recovery preserves higher positions. Valid drafts/preseed, first start, scripted completion and90-record segmented restore remain supported. [Availability Builder evidence](snapshot-availability-builder.md) records the correction and exact regression proofs. Earlier gate failures are diagnostic history, not acceptance evidence.

The independently rerun documented no-model CLI exits0: graph/workflow completed,7 finalized scripted executions, exact single changed file, all checks passed, no active/suspended leases, owned processes, pending outbox or unfinished nodes. `/private/tmp/graph-only-final-deterministic-lifecycle.log`.

Actual configured database: `/Users/peter/code/task-world/orchestrator.db`. Journal: `/Users/peter/code/task-world/.orchestrator/state/history.jsonl` and all discovered segments. No environment/dotenv/global path overrides. Discovery: `persistence-discovery.json`, **69,634,653,775 bytes /176 JSONL files**. Before backup/reset, no actual server or owned run processes remained. Existing inactive backups are preserved. Reset scope excludes9 repository entries,25 routine entries,59 worktree entries, configuration, secrets and authentication. Protected-file fingerprints and directory inventories match; env snapshot store is empty. Complete verified backup and reset are finished. [Actual reset report](actual-reset.md) records the recoverable backup, quarantine scope, normal startup/restart, actual empty dashboard and post-reset no-model completion. Backup: `/Users/peter/code/task-world/.orchestrator/backups/graph-only-cutover-20261028T132148Z/`. Both179-file copies are retained. All G1–G8 acceptance criteria are validated; no remaining blocker. Main backend8000 and dashboard5173 remain running.
