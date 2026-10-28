# Final independent validation

Final state: **G1–G8 validated**, including the required gate, verified actual
backup/quarantine, second normal restart, preserved files and actual Chrome
empty dashboard. The final G8 evidence is recorded at the end of this report.

Fresh Validator inspected the finalized graph-only source, including removal of
stored `current_step_index`, `transition_tracker` and raw-status query helpers.
Production source was read-only. Data, repositories and graph worktrees used
below were disposable. No paid model, active development database/journal,
existing run worktree, main source checkout or Git history was modified by this
validator. This report and temporary proof artifacts are the only authored files.

All commands ran from `/Users/peter/code/task-world/worktrees/graph-only-cutover`
with `UV_PROJECT_ENVIRONMENT=/private/tmp/task-world-graph-only-venv` and
`UV_CACHE_DIR=/private/tmp/task-world-fleet-uv-cache`. Commands importing scripted
collaborators also set `PYTHONPATH` to that worktree. Scripted collaborators run
through production graph dispatch and are independently observed through public
API routes; they do not stub a successful HTTP response.

## Functional evidence

| Rows | Product command and independently observed result |
|---|---|
| G1 | `uv run python /private/tmp/graph-only-final-product-proof.py`: actual `POST /api/runs` rejects both top-level and nested routine legacy choices with **422**. Supported create returns **201**, detail **200/draft**, without a response execution discriminator. |
| G2/G3 | `uv run python /private/tmp/graph-only-correction-validation.py`: a genuinely new process imports `orchestrator.db` first, initializes all **22 tables**, seeds a graph at position **4**, finds **3 factory agents**, and reopens an equal projection. Seven malformed/unsupported semantic metadata inputs each fail the real restore CLI with **exit 1 / 0 runs / 0 events**, despite an earlier valid segment. Catching each bootstrap refusal and committing the caller transaction also leaves **0/0**. A valid current draft restores with **1/1**. |
| G2/G3 | `uv run python /private/tmp/graph-only-startup-backup-validation.py`: unmarked historical SQL and current-wrapped nested legacy journal both refuse **normal and maintenance lifespan before serving**. Historical SQL retains its original table/row; failed journal import leaves **0/0**. Real `orchestrator --json db restore-backup` refuses the historical backup with **exit 1**, preserving the supported target's exact SHA-256. |
| G2 | `uv run python /private/tmp/graph-only-projection-correction-validation.py`: a valid graph draft serves detail/fleet **200**, with complete status/attention. Poisoning only its materialized embedded routine with legacy execution then makes **normal and maintenance startup refuse**, despite intact valid canonical creation. |
| G2/G3 | `uv run python /private/tmp/graph-only-final-old-input-proof.py`: old envelope, current-wrapped legacy snapshot, current-wrapped removed `run_started`, unknown version and malformed JSON each fail the real segmented restore CLI with **exit 1 / 0 runs / 0 events**, then refuse **both normal and maintenance startup before serving**. Every case has a valid preceding segment. |
| G3/G5 | Final product proof creates a real repository and graph through the API, runs the actual worktree preparer, starts through `POST .../start` (**202**), and uses production `SignalConsumer` plus `GraphRunDriver` with scripted worker/verifier. Detail becomes **200/completed**, dispatch order is exactly **worker, verifier**, and the complete obligation result is exactly **one applied / zero blocked**. Trace is **200**, pending actions **[]**, running count **0**. Run: `b9c6cde6-55dc-47ac-a504-1f357b17694a`. |
| G3/G5 | The same proof exports **90** current records, splits an archival segment and active tail, invokes the real restore CLI (**exit 0**), enters the actual normal application lifespan and awaits its normal background graph recovery. Settled detail is **200/completed**, pending actions **[]**, fleet running count **0** with complete status/attention, and legacy detail is **404**. No custom read-model rebuild replaces startup recovery. |
| G4/G5 | Fresh `init_db` and reopen in that proof inspect **37 run columns**: stored cursor, transition tracker and mode are absent. Current public progress index remains graph-derived; the independent builder's detail/digest probe additionally observes index **1** from first planner completed / second planner incomplete. |
| G5/G6 | Erasing canonical graph events and **all** summaries/checkpoints/supervision for the completed run, retaining its current finalization receipt, yields detail/trace/pending **503**. Fleet reports **unknown**, running count **null**, both completeness flags **false**, unknown attention **1**. It never fabricates a draft or empty actions/counts. |
| G4/G5/G6 | `uv run python /private/tmp/graph-only-final-fleet-proof.py`: fresh API-created draft, active, paused and cancelled graphs each read **200** with the matching graph-owned status. Pause/cancel use actual API signal acceptance and production consumer application. All **5** fleet-listed runs read **200**, including former-retirement ID `04818168-f301-4f0b-b755-ed9c4badf901` as an ordinary supported draft. Running count is **1** and both completeness flags are true. Composed routine search + uppercase project + draft filter yields **2** matches, one row per page, `has_more` true then false; fleet-wide running count stays **1**. Paused/cancelled filters each yield **1**. |
| G5/G6 | Independent live HTTP/Chrome proof in `independent-validation.md` covers clarification submission, deferred approval remaining pending, explicitly authorized approval resolution, 60-row fleet pagination/URL state and current segmented recovery. Those contracts remain in graph-owned APIs/events; final independent decision regression below passes. |
| G7 | Inspected `AGENTS.md`, architecture storage/route descriptions, `storage-and-recovery.md`, retained-contract inventory and reconciled ledger. They describe version 1, strict startup refusal, atomic segmented bootstrap, graph-owned recovery, environment/path discovery and complete backup/quarantine rather than migration. Actual reset is tracked separately as G8. |

Exact structured results and logs:

- `/private/tmp/graph-only-final-product-proof.log`; `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-product-vpp4f8q4/results.json`.
- `/private/tmp/graph-only-final-fleet-proof.log`; `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-fleet-3ualovvq/results.json`.
- `/private/tmp/graph-only-final-old-input-proof.log`; `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-old-input-ag6x9x7n/results.json`.
- `/private/tmp/graph-only-final-correction-validation.log`, `/private/tmp/graph-only-final-startup-backup-validation.log`, `/private/tmp/graph-only-final-projection-correction-validation.log` contain the fresh reruns, rather than only prior reports.

Normal startup intentionally rebuilds compact views in a background recovery
task. During that window a restored run can be explicitly unavailable. The
settled recovery assertion above awaits that production task; it does not treat
an immediate transient 503 as final recovered behavior.

## Deletion boundary and retained contracts

Production inspection finds no retirement-policy file/predicate, legacy run
snapshot expansion, legacy fact hydration, old task/attempt/clarification ORM
tables, stored progress cursor/tracker, mutable legacy lifecycle writer, or
execution discriminator in run/domain/frontend models. Creation guards retain
graph-only literals to reject supplied stale choices. Workflow event parsing
has an explicit supported metadata map; unknown legacy families fail. Current
store append, existing SQL initialization, bootstrap, backup restore and rebuild
all have refusal boundaries. Bootstrap validates all inputs before operational
insertion and uses a savepoint for projection failures.

Remaining `legacy` names match `retained-contracts.md`: current graph interaction
protocol, runner receipts/cache/usage semantics, retired-runner explicit
replacement, existing Git checkout handling and offline evaluation comparisons.
They neither select legacy execution nor recreate legacy operational records.
Graph lifecycle service/commands/events, immutable projection ownership,
accepted-tree finalization and current worktree ownership remain authoritative.

## Supporting regression evidence

```sh
uv run pytest -n 0 tests/unit/test_graph_storage_contract.py tests/integration/test_graph_storage_readback.py tests/integration/test_jsonl_bootstrap.py tests/integration/test_api_persistence_startup.py tests/integration/test_cli_graph_only_storage.py tests/integration/test_graph_run_identity.py tests/integration/test_graph_decisions_api.py
```

**69 passed in 15.46s**, `/private/tmp/graph-only-final-validator-regression.log`.
Independent runs of `check_module_imports.py`,
`check_graph_lifecycle_boundaries.py`, `check_graph_projection_boundaries.py` and
`check_transition_ownership_boundaries.py` each exited **0**.

Root owns the required full `make test` gate and final static checks. The final
gate subsequently passed on the atomic source, as recorded below.
The documented deterministic lifecycle CLI was also independently rerun after
its outer timeout correction:

```sh
uv run python examples/recovery/deterministic_lifecycle.py --workspace /private/tmp/graph-only-final-deterministic-lifecycle
```

It exited **0**, JSON `status: passed`, graph/workflow **completed**, exactly
`stage3-smoke.txt` with the expected bytes/mode and clean checkout, **7 finalized
scripted executions**, both mechanical/final acceptance checks **passed**,
completion **passed**, **0 active/suspended leases**, **0 owned processes**,
**0 pending outbox** and **no unfinished nodes**. No model transport ran.
Exact log: `/private/tmp/graph-only-final-deterministic-lifecycle.log`;
run `stage3-deterministic-55fdeaeaa638`.

## Reset/source application review and remaining gate

Reviewed `/private/tmp/graph-only-reset.py` without executing it. It limits reset
to the discovered database, WAL/SHM, active/range/hash journals, checkpoint/lock
and rotation temporaries; checks no DB writer/server lock; creates APFS clones;
compares complete SHA-256/size/stability metadata; requires backup SQLite
integrity **ok**; and moves originals into quarantine outside startup discovery.
It rejects changed scope and preserves repository/routine/worktree inventories.

Reviewed `/private/tmp/graph-only-source-apply.py`: only worktree deltas from the
preserved initial source are copied. Main-checkout hashes must match baseline,
current source or a prior **applied=true** receipt's after-hash. A dry-run cannot
erase that applied receipt. Git operations run only in the source worktree;
unrelated concurrent checkout changes refuse application.

Normal startup worktree cleanup explicitly retains an empty-database fleet and
only expires row-present completed graphs with accepted-tree receipts. Unknown
preserved checkouts remain. Startup also cleans old per-run env snapshots in
the home env store: its observed directory count was **0**, confirmed by root's
preservation manifest. This requires a before/after count during the actual
reset; subsequent disposable normal-lifespan proof isolated its env store.

Independent functional/documentation evidence supports G1–G7, including the
snapshot and concurrent-read corrections independently verified below.
**G1–G7 have independent functional evidence and a passed required gate.** G8 was
held until verified actual backup/quarantine, normal restart, actual empty
dashboard and post-reset no-model product smoke; its completed independent
inspection is recorded below.

## Final diagnostic correction and additional snapshot finding

After the diagnostic's historical shortcut was removed,
`uv run python /private/tmp/graph-only-final-diagnostic-proof.py` exited **0**.
It invokes the real diagnostic CLI as a subprocess against a real localhost
HTTP server. Three cases use JSON/status responses freshly obtained from actual
production API routes: supported draft exits **0** without a graph read;
completed current graph exits **0** after reading graph evidence; erased current
graph detail **503** makes the CLI exit **2**, explicitly unavailable. Scripted
upstream boundary counterexamples prove completed/paused responses carrying
`is_graph_backed: false` now fetch graph and exit **1** with unavailable evidence;
an initialized draft also fetches graph, and an omitted graph-backed field exits
**2**. Evidence: `/private/tmp/graph-only-final-diagnostic-proof.log` and
`/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-diagnostic-boue05k2/results.json`.

Pairing this proof with actual API responses exposed one more G5 availability
gap: the erased run above returned detail/trace/pending **503**, but graph,
scheduler, decisions, runtime and archival views returned **200** with empty,
apparently complete facts. The shared current readers returned `None` at
canonical position zero without checking retained initialized evidence. The
exact red is `/private/tmp/graph-only-final-snapshot-counterexample.json`.
Root was notified immediately; a fresh Builder corrected shared scalar history
integrity and protected recovery from overwriting retained higher positions.

Independent correction proof:

```sh
uv run python /private/tmp/graph-only-final-snapshot-green.py
```

Exit **0**. Three fresh disposable copies of a real API-created, completed graph
exercise erased authority, a matching canonical/summary gap, and a truncated
canonical/summary tail. All **16** public surfaces return **503** both before and
after the **actual normal lifespan and normal background graph recovery**:
detail, trace, pending actions, graph, scheduler, decisions, runtime health,
topology, final blockers, regions, patches, summary/full events, file state,
node detail and evidence digest. Graph health remains **200 / facts unavailable**;
fleet remains **unknown**, running count **null**, completeness **false**.
The truncated case retains snapshot/checkpoint **70** above canonical count/max
**67**, including after normal restart. The matching gap remains count **69** /
max **70** with retained positions **70**. No recovery writer erases that proof
or makes corruption appear healthy. An explicit `/usr/bin/false` runner setting
ensures even a defective rearm cannot invoke a paid model.

Evidence: `/private/tmp/graph-only-final-snapshot-green.log` and
`/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-snapshot-green-lq94vklk/results.json`.

The entire public creation/preparation/completion/segmented-recovery proof was
then independently rerun on corrected source and new disposable state, exit
**0**: `/private/tmp/graph-only-final-product-proof-after-snapshot.log` and
`/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-product-ckrqcvbe/results.json`.
All seven graph/scheduler/decision/runtime/archival views return **200** for both
a valid uninitialized draft and its legitimate accepted-tree baseline before
seed. New run `48aed62d-2c79-4b0d-93a2-9f538331e384` completes with exactly one
applied obligation and no blocked result; **90** intact segmented records restore
through the actual CLI and normal recovery to **completed / pending [] /
running 0**. This closes the concrete G5 snapshot/recovery correction; final
repository gate and G8 remain root-owned requirements.

The independent focused regression after this correction also passed:
`uv run pytest -n 0 tests/integration/test_graph_storage_readback.py` — **7 passed
in 5.58s**, `/private/tmp/graph-only-final-snapshot-regression.log`. The unused
old `read_current_materialized_view` compatibility method has no remaining
production/test definition or callsite.

A final scalar audit identified archival `target_position` as another accepted
graph observation. The Builder reproduced the sole-retained-target case as
**200** before including that field in the same integrity query. Independent
product rerun then passed all four damage variants, including erasing every
other retained highwater/finalization receipt while keeping only archival
position **0**, target **70**. All 16 public reads remained **503** before/after
actual normal startup; archival target **70** remained preserved and fleet
counts stayed explicitly unavailable. Final evidence:
`/private/tmp/graph-only-final-snapshot-green-with-archival-target.log` and
`/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-snapshot-green-1u3zcway/results.json`.

## Concurrent current-history finding

The required gate exposed a timing failure. Root requested an independent
concurrent probe before correction:

```sh
uv run python /private/tmp/graph-only-final-concurrent-history-proof.py
```

It failed the intended behavior assertion, **exit 1**. A real SQLAlchemy
`after_cursor_execute` observer coordinates a separate real SQLite/graph-store
writer between the authority count/min/max statement and highwater statement.
The writer commits a valid contiguous append from position **4 to 5**; the public
`GraphEventStore.require_current_history_position` then incorrectly reports
`history_incomplete`. The observer changes neither SQL nor returned data; no
mock/patch is used. This proves the false corruption result independently of
the process-pool wrapper that obscured the gate exception.

Exact red: `/private/tmp/graph-only-final-concurrent-history-red.log` and
`/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-concurrent-history-inepdp31/results.json`.
Root/Builder were notified immediately. The correction makes authority,
highwater, summary generation and owner-row selection share an atomic SQL
snapshot; ORM owner rows refresh from that same statement.

The **unchanged** independent concurrent probe then exited **0**:
`/private/tmp/graph-only-final-concurrent-history-green.log` and
`/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-concurrent-history-g5q7r9wi/results.json`.
The same observer still proves a real writer commits position **4 to 5** between
statement execution and result consumption. The reader now returns **complete**
at consistently captured position **4**, without false corruption.

Both key product matrices were independently rerun on the final atomic source,
each exit **0**:

- Four corruption variants, all 16 surfaces unavailable before/after actual
  normal startup, with retained highwater preserved:
  `/private/tmp/graph-only-final-snapshot-atomic-green.log` and
  `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-snapshot-green-c61b_ao8/results.json`.
- Fresh API creation, all valid draft/preseed graph views **200**, scripted
  worker/verifier completion with one applied/no blocked obligation, 90-record
  segmented CLI restore and actual normal recovery to completed/pending[]/
  running0: `/private/tmp/graph-only-final-product-proof-atomic-green.log` and
  `/var/folders/sb/19pvn34j4116vwhtsttw0hbr0000gn/T/graph-only-final-product-c9574wke/results.json`.
  Run: `e7ecdce7-bdc3-4774-a34f-9d3ebc4736a3`.

This closes the independently reproduced concurrent G5 failure. Its focused
proof alone is not treated as complete acceptance; the required final gate
below supplies the broader regression evidence.

## Required final gate and pre-reset readiness

Root's final foreground `make test` exited **0** on the atomic source:
**6,427 Python passed / 5 skipped**, **213 graph qualification passed**,
**516 UI tests passed**, UI lint/typecheck passed.
`/private/tmp/graph-only-final-gate-atomic.log` was independently inspected.
Root also reports Ruff format over 777 files, Pyright **0 errors**, and all
architecture boundary checks passing. The ledger reconciles G1–G7 as validated.

The source application receipt reports **207 paths / 13 deletions / no concurrent
conflicts**, preserving the initial uncommitted fleet source. The actual-process
inventory reports **no owned execution candidates**, and root's protected hashes
and repository/routine/worktree inventories remain unchanged before reset.
The backup was held at this point pending its complete **179-file** verification.
Its completed manifest and actual API/UI were then independently inspected as
recorded below.

## Actual backup, reset and normal-restart acceptance — G8

Root performed the explicitly authorized reset after the final gate. Backup:
`/Users/peter/code/task-world/.orchestrator/backups/graph-only-cutover-20261028T132148Z/`.
The manifest records **179 files / 69,634,653,775 bytes**, complete original/copy
SHA-256 matches, backup SQLite integrity **ok**, and phase **quarantined**.
`verified-copy/` and `quarantined-originals/` both remain recoverable.

Independent command:

```sh
uv run python /private/tmp/graph-only-final-actual-reset-review.py
```

Exit **0**; `/private/tmp/graph-only-final-actual-reset-review.json` and `.log`.
The reviewer verified existence and exact size of **all 179 files in both backup
sets**, recomputed full SHA-256 of the active journal/checkpoint/lock in both,
and confirmed all **175 old range/hash segments** are absent from active paths.
The complete original/copy hash pass and SQLite integrity result were performed
by the reset owner and independently inspected in the manifest, rather than
misrepresented as another independent 69 GB rehash.

The independent review also recomputed the three protected configuration,
secret and Codex-authentication file hashes without displaying their contents;
all match the pre-reset manifest. The **9 repository / 25 routine / 59 worktree**
entry inventories match exactly; home env snapshot inventory remains **0**.
No live database was opened directly by this reviewer.

After the **second normal backend restart**, independent real HTTP reads at
13:29:33 UTC (09:29:33 America/New_York) observed `/health` **200/ok**,
`/api/runs/fleet` **200 / runs []**, total/fleet/running/unknown-attention counts
all **0**, both completeness flags **true**, `has_more:false`, and former legacy
ID `04818168-f301-4f0b-b755-ed9c4badf901` **404**. Root's initial and restarted
API receipts show the same result. The quarantined old recovery inputs did not
repopulate the operational store.

Actual Chrome at `http://127.0.0.1:5173/`, reloaded after that restart, visibly
showed **“Running across fleet: 0 · Matches: 0 · Displayed: 0”** and
**“No runs exist yet. Create a run”**, updated 09:29:37 America/New_York. Both AX
readback and a screenshot were independently observed through CUA. Chrome tab
**1613680128** was marked as a deliverable and left open. No application data
was changed by the browser review. Chrome MCP's permission review timed out;
the supported CUA fallback completed the read-only visual proof.

Root's post-reset documented no-model CLI evidence was independently inspected:
`/private/tmp/graph-only-post-reset-smoke.json` and `.log`, run
`stage3-deterministic-693a694e58d8`. It reports exit **0 / passed**, graph/workflow
completed, **7 finalized scripted phases**, exact sole `stage3-smoke.txt`, clean
checkout, mechanical/final checks and completion passed, **0 active/suspended
leases**, **0 owned processes**, **0 pending outbox**, and no unfinished nodes.
Its disposable workspace did not add history to the actual application. This
matches this validator's independent documented CLI execution earlier in the
same acceptance chain.

G8 is independently accepted. There are no remaining functional rows or known
concrete gaps; the root owns final documentation synchronization and delivery.
