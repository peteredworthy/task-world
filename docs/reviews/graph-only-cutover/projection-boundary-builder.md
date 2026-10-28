# Current metadata and graph readback correction

This fresh Builder correction closes the independently reported materialized
metadata gap in G2 and the pre-seed/trace availability gaps in G5/G6. All work
and probes used the cutover worktree and disposable persistence. No active
application history, main-checkout Git state, or paid model was used.

## Current database metadata refusal (G2)

The database version, schema, and canonical events can all be current while a
materialized `runs` row contains unsupported nested metadata. Before the fix, a
valid creation event plus an embedded routine changed to
`execution_mode: legacy` survived normal lifespan startup and reached detail and
fleet responses.

`db/format.py` now shares the supported domain validation between canonical
creation metadata and materialized metadata. `db/access/connection.py` streams
the constrained materialized values during startup and refuses unsupported
values before serving. This reuses `RoutineConfig` and the current source,
runner, merge, environment, usage, timestamp, and graph-budget schemas. It adds
no historical reconstruction, repair, migration, or identity exceptions.

The materialized status remains draft creation metadata. Applied lifecycle
continues to come from graph facts. A valid graph draft requires no seeded graph.
The dead transition tracker validator/select were removed in coordination with
the separate dead-storage deletion pass.

- Behavioral red: the new real lifespan case served a supported draft and
  fleet, then failed to refuse that same database after the nested legacy
  mutation. Nine additional unsupported current-row cases also failed before
  implementation; 32 existing startup/storage cases passed.
  `/private/tmp/graph-only-projection-boundary-red.log`.
- Initial green: 42 startup/storage cases passed, including normal lifespan
  refusal and unchanged unsupported row contents after refusal.
  `/private/tmp/graph-only-projection-boundary-green.log`. The later dead-tracker
  deletion removes its now-obsolete mutation case.
- Independent validator reran its separately authored original probe after the
  fix. The independent validation report owns that product proof.

## Initial tree acceptance and erased history (G5/G6)

The initial accepted-tree baseline is written before graph seeding. Treating it
as proof that graph execution had existed made the legitimate pre-seed window
look like erased canonical history.

`health_evidence_readers.py` now recognizes an accepted-tree graph finalization
commit receipt as execution evidence, while initial-tree acceptance alone does
not claim execution. Existing checkpoint, snapshot, and supervision evidence
continues to prevent erased current history from becoming a draft.

- Red: real `GraphRunFinalizer.ensure_initial_baseline()` followed by the API
  detail path returned 503 `history_incomplete`; the three existing corruption
  scenarios passed. `/private/tmp/graph-only-preseed-health-red.log`.
- Green: the same pre-seed run returns draft200 and start202, then the real
  `SignalConsumer` and a scripted `GraphRunDriver` execute worker/verifier and
  return completed200 with exactly one applied obligation and no blocked
  receipt. The test also erases all graph authority, summaries, checkpoints,
  snapshots, and supervision, and proves the retained finalization receipt alone
  still makes detail503 unavailable. All four scenarios pass.
  `/private/tmp/graph-only-preseed-health-green.log`.
- Independently created fresh database and repository also passed the real API
  create201, worktree preparation, start202, scripted completion200 path with
  obligation statuses exactly `["applied"]`.
  `/private/tmp/graph-cutover-validator/completion-isolated.log`.

## Trace availability (G5)

The trace route still guessed history availability from row status, which stays
draft metadata for all current graph lifecycle states. It now validates canonical
lifecycle availability before reading bounded execution history. Removed row
status guesses cannot turn erased or gapped current history into an available
empty trace.

- Red: all three corruption scenarios returned trace200 and
  `availability: available`; `/private/tmp/graph-only-trace-readback-red.log`.
- Green: all three now return trace503, and valid empty draft trace remains200.
  The obsolete completed-row fixture was replaced with seeded graph history
  whose authority is erased. Seven history/readback cases pass.
  `/private/tmp/graph-only-trace-readback-green.log`.

The lifecycle retention fixtures retain a supported draft metadata status and
their deliberately old metadata timestamp, while canonical failed/reopened
graph facts continue to prove that active worktrees survive retention.

## Supporting checks

All nine edited Python files pass Ruff check and format check. Full Pyright
reports zero errors/warnings; `/private/tmp/graph-only-projection-boundary-pyright.log`.
Expanded startup/storage/CLI/current lifecycle/history regression passes
**84 tests, 4 deselected**, recorded in
`/private/tmp/graph-only-projection-boundary-regression.log`. The root orchestrator
owns the final gate, independent acceptance, requirements ledger reconciliation,
and authorized backed-up reset.
