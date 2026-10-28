# Current graph history availability correction

Affected requirements: G5 (graph-owned lifecycle and recovery), G6 (truthful current views and fleet uncertainty), G7 (documented ownership). Work stayed in the isolated cutover worktree; no live persistence, main Git, or paid transport was used.

## Observable failures and counterexamples

The independent validator completed a disposable graph through the real API, worktree preparation, signal consumer and scripted driver, then erased its canonical graph events and disposable views while retaining the completed finalization receipt. Detail/trace/actions correctly refused the damaged history, but graph, scheduler and other current views fabricated empty facts.

Red route tests cover graph, scheduler, decisions, runtime health, topology, final blockers, regions, patch attempts, summary/full events, file-state, node detail and evidence digest. The first run failed five cases while a valid uninitialized draft passed: `/private/tmp/graph-only-snapshot-red.log`. A separate production startup counterexample showed recovery replacing a retained position19 snapshot with position1 after matching tail loss: `/private/tmp/graph-only-snapshot-recovery-red.log`. A sole dirty archival target also falsely yielded available empty facts: `/private/tmp/graph-only-snapshot-archival-red.log`.

## Owning boundaries and implementation

`GraphHealthEvidenceReader` now owns one shared scalar integrity proof: unique run/version keys plus count/min/max establish contiguity, and graph-owned positions cannot exceed the authority end. Evidence includes event/node summaries, normalized node facts, artifact references, projection checkpoints/snapshots, supervision, archival published and target positions. When authority is empty, retained archival/outbox rows and a completed graph finalization receipt also prove prior initialization. An initial-tree baseline alone remains a valid pre-seed draft.

`GraphEventStore` public snapshot/checkpoint, summary/full-event and file-state readers, plus the session-owned archival and node-detail readers, require this proof before returning current facts. Corruption raises `GraphReadModelUnavailable` with `history_incomplete`; health retains its explicit unavailable-facts response. The existing lifecycle boundary also consumes the same proof, preserving fleet unknown status and null/incomplete counts. Evidence-digest callers already enter through that guarded lifecycle service.

Recovery and maintenance validate the same proof before loading, deleting or replacing graph read models. They cannot erase retained high-water evidence to make shortened history look healthy. Intact authority can still rebuild missing disposable caches. Public reads do not decode/replay history or repair caches. The proof adds scalar count/position and indexed existence queries; it does not select event bodies, checkpoint envelopes or snapshot JSON bodies.

Deleted the unused `read_current_materialized_view` method and its `_materialized_views` constant. No production or test consumer existed; its old-database migration explanation contradicted the supported storage contract.

## Regression evidence

- Eight current-storage cases pass, including valid draft/preseed views, erased authority, matching gaps, truncated tails, completed-receipt-only evidence, startup preservation, and sole archival target evidence.
- Broad opt-in regression ran189 cases over graph store/API/read contracts/file-state/evidence digest/lifecycle/startup:186 passed; three failed-outbox fixtures needed a canonical contiguous event and explicit archival publication. Their corrected focused rerun passed all3: `/private/tmp/graph-only-snapshot-outbox-green.log`. The broad log is `/private/tmp/graph-only-snapshot-regression-final.log`; final whole-project gate is owned by the root agent.
- Bounded file-state fixtures now preserve contiguous positions while retaining their deliberately malformed irrelevant payload. Digest/health SQL assertions allow scalar high-water probes while still forbidding checkpoint envelopes and snapshot-body reads. The opt-in packing test now asserts the current read-contract revision instead of stale revision1.
- Whole-tree Pyright:0 errors/warnings. Modified-file Ruff and formatting checks, graph projection/lifecycle boundaries and worktree whitespace check passed.

Independent validation reran all16 public reads for complete erasure, matching gap, truncated tail and sole archival target both before and after actual normal startup. Every damaged read returned503; health and fleet remained unavailable/unknown, and higher retained positions survived recovery. Valid draft/preseed API flows, real first start/scripted completion, and90-record segmented CLI restore plus normal recovery remained supported. Independent logs: `/private/tmp/graph-only-final-snapshot-green-with-archival-target.log` and `/private/tmp/graph-only-final-product-proof-after-snapshot.log`; see `final-validation.md` for the validator's durable report.

## Concurrent writer correction

The required graph qualification gate exposed a real concurrency failure after this first correction: its joined blocked case raised lifecycle `history_incomplete` while the normal graph writer committed its pause. A temporary diagnostic process wrapper preserved the underlying traceback instead of allowing exception pickling to hide it: `/private/tmp/graph-snapshot-joined-parallel.log`. Eight other joined cases completed normally. No exception serialization workaround or qualification suppression was added.

The validator then reproduced the cause deterministically with two real SQLite sessions: an observer let a valid writer commit position4→5 after the reader's authority scalar query but before its retained-evidence query. The intact stream was incorrectly rejected. Red proof: `/private/tmp/graph-only-final-concurrent-history-red.log`.

Authority count/min/max, retained high-water evidence and compact summary parity now come from one SQL statement. Authority integrity remains independent of missing or stale disposable summaries, so intact authority can still rebuild those caches. Projection snapshot and full checkpoint owners join that same statement and refresh existing identity-mapped rows; a reader cannot pair an earlier authority position with a later owner generation. Only empty streams need the completed-finalization receipt probe, and that probe re-reads all scalar facts in a single statement too. No request-time history replay or unbounded decode was introduced.

A new real HTTP regression coordinates an actual concurrent writer through a SQL cursor observer; it now returns an available graph projection. All9 storage/race cases pass: `/private/tmp/graph-only-concurrency-routes-green.log`. Another132 opt-in graph API/store/read-contract/digest cases pass: `/private/tmp/graph-only-atomic-regression.log`. Whole-tree Pyright is clean after an explicit SQL boolean-expression type annotation: `/private/tmp/graph-only-atomic-pyright-fixed.log`.

The validator independently reran the unchanged two-session probe (writer commits5, reader consistently observes complete position4), all four corruption variants before/after normal startup, and fresh API creation/preseed/start/scripted completion plus segmented restore/normal recovery. All exited0: `/private/tmp/graph-only-final-concurrent-history-green.log`, `/private/tmp/graph-only-final-snapshot-atomic-green.log`, `/private/tmp/graph-only-final-product-proof-atomic-green.log`. The final whole-project gate remains the root agent's acceptance owner.
