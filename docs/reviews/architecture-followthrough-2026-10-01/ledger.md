# Architecture follow-through — 1 October 2026

Source recovery: `docs/reviews/architecture-recovery-2026-10-01/README.md`.
Worktree: `/Users/peter/.codex/worktrees/architecture-recovery-followthrough/task-world`.
Branch: `codex/architecture-recovery-followthrough`.

The user authorized implementation of F01–F04, F06, F07; F05 is deferred.
F08 requires deeper explanation/connected-node analysis. F09 requires quantified
benefit before any refactor. No schema migration framework or compatibility
migration code. Targeted operational SQL is authorized if required, with a
concrete inspected change and recovery copy; never rewrite canonical execution
history speculatively or alter a running database behind its writer.

| ID | Required behavior and acceptance | Product proof | Regression evidence | Status / remaining gap |
| --- | --- | --- | --- | --- |
| R01 / F01 | Current graph is the only readback implementation. Completed executions appear in graph history; detail, digest and activity agree. Remove obsolete attempt/task read APIs/clients/types where replaced, rather than repopulating legacy rows. Preserve bounded reads and unavailable states. | Completed production graph/API proof covers two finalized receipts, detail/digest/activity/SSE labels, and actual serialized API rows consumed by UI. Independent extension covers repeated-node pagination and usage. | 70 builder Python cases and 5 UI cases; red API metrics regression preserved 741 ms / 7 actions after fix. | implemented; independent product proof green; required gate components passed |
| R02 / F02 | Routine/compiled-node Agent bindings use stable IDs; rename preserves binding/prompt. Missing referenced ID must not silently drop instructions. Defaults have stable identity; names remain labels. No runtime name-compatibility or migration framework. | Actual API rename and old-label reuse preserve compiled ID/prompt; missing ID fails explicitly. Concurrent seeding preserves defaults and handles occupied labels. | Builder's combined F02/F04 matrix: 300 Python / 19 UI cases. Independent API, YAML, seeding, dispatch and concurrency probes passed. | independently validated; required gate components passed; no live-data cutover applied |
| R03 / F03 | Task/step ownership uses stable IDs, separate from mutable labels, without slash encoding or duplicate-owner collapse. Compiler, decisions, clarification, progress and UI use one authoritative identity. | Lossless owner tuple yields stable opaque region. Slash-bearing owners remain distinct; reparsed/renamed routine and start/pause/resume preserve ownership. Generated node collisions return API 422. Malformed/template owners reject rather than change meaning. | Final builder: 123 focused and 63 broader cases. Independent extension covers same-patch ownership and three-owner collision; final independent probe adds 36 controlled dynamic rejections and 18 actual API rejection cases. | independently validated; required gate components passed |
| R04 / F04 | Effective profile precedence: task spec > named Agent profile. Resolve via selected runner model defaults, then explicit/fallback runner model; preserve sealed reliable-plan assignments and explicit user-selected runner. | Six actual settings/runner-construction cases passed. Independent reliable-plan driver observed sealed model in actual thread/start JSON-RPC packet despite conflicting mutable defaults. | Combined builder matrix above plus independent identity-process validation. | independently validated; required gate components passed |
| R05 / F05 | No current-reference cleanup requested. | n/a | n/a | out of scope; docs affected by implemented changes still updated |
| R06 / F06 | Recovery confirms exact reported root has exited before worktree reuse; unknown observation fails closed. No descendant containment expansion. | Real subprocess root is GONE immediately after production executor recovery; its child remains ALIVE. Unknown observation retains conflict reservation. Historical partial identity now refuses recovery without signalling uncertain PID. | Both real subprocess counterexamples failed before their repairs; 10 process tests pass. Independent probes confirm exact-root exit and historical refusal. | independently validated; required gate components passed; details in identity-process-validation.md |
| R07 / F07 | Remove unused experimental central error hierarchy and its example-only tests; retain current domain exception/API contract. | Standalone real app/temp SQLite GET missing run returned 404 with run_not_found payload; independent probes also check missing routine and Agent. | Symbol absence; real API error cases pass. | independently validated; required gate components passed; details in identity-process-validation.md |
| R08 / F08 | Explain terminal predicates and connected-node alignment with concrete states, edges, ports/records, retries, accepted outputs and consumer readiness. Separate necessary distinctions from redundant rules and identify real gaps if found. | Three public-command → SQLite → fresh-session probes connect ordinary/expired/replaced callbacks to binding and verifier scheduling. | 183 selected cases passed; source-bound diagram and eight interacting examples in connected-analysis.md. | analysis validated for stated bounded scope; no new functional inconsistency demonstrated |
| R09 / F09 | Quantify direct/transitive consumers, signatures/imports affected, hydration/behavior/runtime consequences and realistic net benefit. No broad reference refactor based only on attribute counts. | Six signature declarations / one import; signature-only saves zero queries/hydrations. Optional 3-vs-40-column query microbenchmark saves 0.12–0.19 ms median on two fixtures, with no tail-latency claim. | Reproducible source-bound metrics and 200 interleaved samples/path/fixture under evidence/connected. | analysis validated; optimization deliberately not implemented |
| R10 / overall | Answer whether small findings establish strength or expose analysis limitations, including blind spots and strongest counterevidence. | connected-analysis.md distinguishes tested ownership boundaries from residual integration defects and explicitly lists untested interaction space. | Parent reviewed the evidence and source owners; implementation acceptance remains separate below. | assessment complete; implementation and required gate components complete |

## Decisions and boundaries

- F01: support only current graph behavior; no legacy task-row hydration repair.
- F02/F03: stable IDs; no migration code required. Existing operational state may
  be updated by explicit one-off SQL where necessary and safe.
- F04: task specification profile wins over Agent profile.
- F06: exact root only; join/check root and do not expand into process-tree management.
- F07: remove the experimental hierarchy rather than making it canonical.
- Tests use real objects, SQLite, Git and injected scripted collaborators; no mocks.
- No paid model run is needed or authorized by this work.

## Baseline and verification

Baseline: readback builder 36 focused cases; Agent/profile builder 147 focused
cases; root/error builder 31 cases (27 default plus 4 opt-in subprocess cases).
The connected-contract analysis separately ran 183 selected cases. These counts
may overlap and must not be summed as a distinct total. Recovery pass recorded
47 selected cases passing on the initial source; those are context, not this pass's gate.
Each builder must record an intended-behavior counterexample before source edits,
then actual product-path evidence. Independent validation follows implementation.

The first integrated default run produced 51 failures, 6,381 passes and four
skips. Most failures exposed raw-event test setups without the newly required
Agent records. Those setups now bootstrap explicit real Agents; dispatch still
rejects missing IDs. One production-owned deterministic qualification helper
also needed explicit initial bootstrap, reproduced through its public all-ten
scenario entry point before repair. The repair selection passed 105 assigned
cases and six opt-in qualification cases. Two localhost TCP cases required the
permitted environment and passed there.

The gate also enforced a deliberate disposable projection checkpoint bump
from schema 25 to 26 for the validated ID shape. The maintained read contract
is revision 11. The API cost regression now asserts captured cost and explicit
unavailability, rather than retired read-time repricing. Codec/API repair cases:
13 passed. The first UI run exposed seven retired-attempt fixtures and two
old compound-owner fixtures; these now use current graph proof. The repaired
three-file UI selection passed 17 cases, and the complete UI gate passed lint,
TypeScript and all 513 tests across 67 files. No assertions were suppressed and
no checks were bypassed.

The complete default rerun passed **6,437 tests with four skips** in 122.42 s.
The first qualification rerun passed its eight serial timing cases and 147
parallel cases; one remaining app-owned raw fixture timed out. Its app was
created without lifespan startup or Agent bootstrap. The same missing-Agent
condition was reproduced independently, and the exact test repeated its
60-second timeout before repair. Explicit fixture bootstrap corrected it:
8.93 s, with the timeout and all behavioral assertions unchanged. No production
code changed after the passing default and UI stages. The final qualification
rerun passed its audit, eight serial timing cases, and all 148 parallel cases.


## Final integrated acceptance

All required `make test` components passed. The default and UI stages were
retained after their successful runs; the failed qualification component was
rerun after its final fixture-only bootstrap repair. No production code changed
between those successful stages. No full opt-in `make test-slow` run or paid
model test was claimed; the targeted slow/process and independent product
proofs above supplement the required gate.

| Check | Final result | Receipt |
| --- | --- | --- |
| Complete default Python suite | 6,437 passed, 4 skipped; 122.42 s | [Default stage](evidence/gates/default-suite.log) |
| Graph qualification collection audit | passed | [Qualification](evidence/gates/graph-qualification.log) |
| Serial projection timing | 8 passed; 7.67 s | Qualification log |
| Parallel graph qualification | 148 passed; 111.49 s | Qualification log |
| Full UI gate | lint and TypeScript passed; 513 tests / 67 files passed | [UI](evidence/gates/ui.log) |
| Ruff check and changed-file format | passed; 71 Python files formatted | Final parent command output |
| Full Pyright | 0 errors, 0 warnings | Final parent command output |
| Projection, lifecycle, transition-ownership, signal-routing, module-import boundaries | passed | Final parent command output |
| Whitespace/diff check | passed | Final parent command output |

[Final source hashes](evidence/gates/source-hashes.json) cover changed production
and test files. Historical analysis captures remain labeled with their original
source snapshot. Earlier independent reports' narrower counts are not added to
the gate counts. Existing skips were not introduced or changed by this work.

R01–R04, R06–R10 are complete within their documented scope. R05 remains
intentionally out of scope. The worktree remains uncommitted and unmerged;
there is no live database cutover or deployment.
