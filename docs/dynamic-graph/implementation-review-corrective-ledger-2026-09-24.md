# Dynamic graph corrective ledger — 2026-09-24

Source: the independent 27-finding review of the uncommitted implementation on
`f52f5ea4b`, the combined implementation review, and the prior resolution
ledger. This ledger supersedes the prior ledger's validation claims where they
conflict with observed product behavior. The matrix below records the initial
failure state; the outcome table and evidence journal record the corrective
pass. Existing work was preserved during the pass.

## Pass order and safety

1. Establish focused red baselines for each area. Protect the current
   uncommitted work; do not reset or overwrite it.
2. Repair user-facing regressions and run admission first: UI decisions,
   scheduler starvation, check command handling, budget failures, and draft
   run start.
3. Close semantic and integrity gaps in coherent slices. Each builder adds a
   behavioral test that fails for the expected reason before changing code.
4. Independently exercise the real API, CLI, graph driver, or projection path;
   then run focused tests and the required lint, type and test gates. Slow
   performance limits must be measured without parallel timing contention.
5. Reconcile each row with exact evidence; passing tests alone do not close it.

## Requirements

Each row lists the required observable behavior and the product proof that will
be needed. “Regression” means a behavioral test at the same boundary, plus the
relevant existing suite. All rows start **open**; the previous resolution ledger
is implementation evidence, not proof of closure.

| ID | Required behavior / acceptance | Product proof needed | Status / present gap |
| --- | --- | --- | --- |
| C01 | The UI sends a graph-position precondition with every gate verdict and handles stale responses. | Approve and reject through the actual UI/API request path. | Open: modal omits field; 422. |
| C02 | Authority denial records a denial while preserving a viable downstream disposition; every decision has node-kind semantics. | API denial followed by graph drive to a documented terminal or alternate path. | Open: denial completes node and permanently blocks descendants. |
| C03 | Operator identity comes from trusted authentication/context and is distinguishable from controller actions in the audit event. | API decision and event readback with trusted actor. | Open: client claims decider; audit says controller. |
| C04 | A cache-authority mismatch does not consume the sole grant or starve other ready nodes. | Two-ready-node driver run with first node mismatched, second granted. | Open: reproduced starvation. |
| C05 | Environment-variable-prefixed check commands execute and report their actual result. | `FOO=1 true` through check executor. | Open: misreported missing tool. |
| C06 | npm, yarn and pnpm projects set up only the matching package manager; a passing check remains passing. | Candidate workspace checks for all three lockfile types. | Open: yarn/pnpm overridden by npm setup error. |
| C07 | An invalid stored graph budget pauses the run with an actionable reason. | Start a draft run with malformed stored config and inspect API status. | Open: run remains ACTIVE silently. |
| C08 | Draft runs whose routines have become invalid pause with a reason instead of crashing start. | Start an existing draft against an incompatible routine. | Open: inferred uncaught ValueError. |
| C09 | CLI graph run creation persists a resolvable routine version and can start. | CLI create then API/CLI start in disposable repository. | Open: routine omitted. |
| C10 | All shipped routines have an explicit compatible execution route; graph creation must not default to a 422 for four shipped routines. | Create each shipped routine using documented defaults. | Open: four default 422s. |
| C11 | Configured builder/verifier Agent system prompts reach graph executions per AGENTS.md. | Run graph task with sentinel Agent prompt and inspect dispatched context. | Open: prompts ignored. |
| C12 | Genuine non-decision submission conflicts do not spend model rejection budget; no error-wording heuristic controls classification. | Conflict submission and budget readback. | Open: conflict counted; wording check remains. |
| C13 | Merge-back compares accepted tree before committing so a mismatch leaves no retry-poisoning commit. | Mismatched disposable branch, retry after correction. | Open: check occurs after commit. |
| C14 | Unknown node IDs in strict `agent_died` replay reject the event before append. | Real event-store append and full replay. | Open: reducer silently ignores. |
| C15 | Patch validation rejects a new edge into a running or completed node. | Submit patch against active/completed target. | Open: accepted. |
| C16 | Every relevant reference field survives compact event retention and is validated on replay. | Event fixture matrix through compact replay and invalid-reference append. | Open: 12 known fields dropped. |
| C17 | Verifier and check claims cannot conflict with any accepted write. | Write after claim and observe rejection or claim invalidation. | Open: stale claims remain accepted. |
| C18 | Legacy completion rejects an empty grade list. | Complete verification via public workflow/API with no grades. | Open: empty list passes. |
| C19 | Verifier context excludes the builder's own summary when independent verification is required. | Inspect dispatched verifier prompt in a real graph run. | Open: summary leaks. |
| C20 | CLI adapter work that legitimately finishes after root-process exit is not prematurely killed, while escaped descendants remain fenced. | Real subprocess post-exit callback and quiescence probe. | Open: monitor cancels it. |
| C21 | A crash with both parent and child dead can recover without manual operator action. | Real process-death recovery driver run. | Open: operator required. |
| C22 | Duplicate policy owners, unbound checks and rejection feedback agree with canonical typed state. | Representative driver/API traces for each policy. | Open: narrowed, not closed. |
| C23 | Check environment setup binds the candidate and package manager and reports setup errors accurately. | Candidate snapshot checks with dependency changes. | Open: npm-only partial behavior. |
| C24 | Regioned replay is subquadratic at representative scale without changing answers. | Replay benchmarks at 50/100/200/1000 regions plus parity. | Open: improved but quadratic. |
| C25 | Checkpoint schema/version changes track all retained structural changes and old checkpoints rebuild safely. | Stale checkpoint replay and schema fixture. | Open: partial guard. |
| C26 | Required qualification, slow tests and runner dispatch-contract checks run in a dependable gate. | Invoke documented gate and see a deliberate failure detected. | Open: slow tier un-gated; missing runner contract matrix. |
| C27 | Slow timing tests are reliable under supported load, and flaky slow cases are understood. | Slow tier under its configured runner count, repeated affected cases. | Open: five failures under parallel load. |
| C28 | Budget, retry, lifecycle, rejection and diagnostic policies have consistent typed ownership. | Cross-path create, recovery, conflict and readback trace. | Open: prior consolidation partial. |
| C29 | Model-facing evaluation has frozen fixtures and independent oracles before authorized paid execution. | Protected fixture hashes, bounded launch and accepted-product evidence. | Open: prerequisites incomplete; do not launch paid work. |

## Evidence journal

The current outcome is based on code inspection and independent reruns, not a
builder's passing-test count alone. **Verified** means the named behavior was
observed on the relevant boundary. **Partial** means a reproduced gap was
narrowed but the stated acceptance is still broader than the proof.

| Status | IDs | Evidence and remaining work |
| --- | --- | --- |
| Verified | C02, C03 | API decision tests show authority denial fails the graph with `authority_not_granted`; authenticated subject or server local-operator identity is stored as HUMAN, regardless of client label. |
| Verified | C05 | Real check execution runs `FOO=1 true` and reports its exit status. |
| Verified | C07, C08 | Real driver start pauses malformed stored budget and now-invalid draft routine with actionable reasons. |
| Verified | C09, C10, C11 | CLI graph create persists its routine and starts; four shipped legacy-only routines use explicit legacy mode; real SQLite graph dispatch includes the configured Agent system prompt. |
| Verified | C04, C12, C13, C14, C15 | A real Git/SQLite driver gives the sole grant to an eligible node while deferring a cache-mismatched peer. Real SQLite callback redelivery with the same delivery ID and changed content returns typed `stale_binding` without adding a rejection event; no wording-based count classifier remains. Disposable Git retry leaves no mismatched branch commit, including a hook rewrite; SQLite rejects unknown `agent_died` before append; patch submission rejects edges into leased/running/completed targets. |
| Verified | C16, C18, C19, C25 | The canonical reference-field matrix now covers every payload `_id`/`_ids` field: compact replay retains prior graph relationships and strict replay rejects dangling or wrong-kind cleanup references. A real SQLite append of a dangling file-state cleanup ID leaves the event head unchanged. Empty legacy grade lists fail; API skip/condition fixtures now grade a real requirement. A full worker→verifier graph run confirms the verifier prompt excludes the builder summary while retaining the task objective, requirement, and candidate ID; the compiler now supplies the previously missing verifier objective. Checkpoint schema 22 and its structural fingerprint reject stale envelopes and rebuild from events. |
| Partial | C01 | A rendered GraphPanel emits exact approve/reject bodies that a disposable seeded FastAPI ASGI app accepts with 200; both decisions persist HUMAN events, stale repeats return 409, and omission of `expected_graph_position` returns 422. The UI keeps the modal open on a stale response. A browser-to-live-network API run was not performed. |
| Partial | C06 | Yarn/pnpm setup no longer invokes npm, with a real pnpm candidate probe. A passing command now keeps `passed` classification even when optional dependency setup fails; the setup failure stays in its evidence, and a real disposable-workspace case exercises this. A real yarn install is outstanding. |
| Partial | C22, C28 | Duplicate redelivery now returns durable category/evidence/diagnostic in a real SQLite runner-facing test. Run-wide rejection policy, unbound-check kind policy, and broader policy ownership remain open. |
| Partial | C17 | Accepted candidate-bound checks can read a commit-verified snapshot beside a live writer. Real concurrent Git/SQLite tests prove verifiers and unbound checks serialize against writes. Verifier snapshot relaxation was tested and reverted because managed submission would still stage the shared checkout and could label a different tree with the verifier's accepted snapshot ID. |
| Partial | C20, C21 | Real subprocess probes caught detached writers that old exit/tree observations treated as quiescent. Those observations now fail closed. CLI is explicit as unsupported for graph dispatch and remains available for legacy execution. OS-enforced descendant containment and terminal adapter proof are required before CLI graph completion or automatic crash recovery can be supported. |
| Partial | C23, C24 | Candidate-bound package setup and npm/pnpm behavior were checked; all package managers and dependency-state cases are not exhausted. A mixed 1,000-region replay fell from 2.54 s to about 0.10 s with full/incremental/checkpoint parity; other transitions may still derive regions quadratically. |
| Partial | C26, C27 | `make test` and pre-commit now require UI tests, deterministic graph qualification, serial replay timing, a scale-ratio replay check, and a registered-runner contract matrix. A collection audit anchors critical cases and rejects selected external, excluded-suite, or skipped tests. A new CI workflow installs locked dependencies and invokes the same gate, but has not run remotely. The entire slow tier is not a required gate; its other prior flaky cases have not been made load-independent. |
| Open | C29 | The five-case paid model evaluation was not launched. Frozen model-facing fixtures, protected independent oracles, a whole-turn deadline/close contract, and run-wide rejection enforcement are still missing. One legacy external Codex CLI smoke test ran during the broad slow-tier audit and exited 1; it has since been put behind explicit opt-in. Prior authorization does not remove the five-case prerequisites. |

### Independent validation on 2026-09-25

- `UV_CACHE_DIR=/private/tmp/task-world-uv-cache make test` passed with local
  process inspection and loopback after the final compiler, check-result, and
  claim-test pass: 6,834 default tests passed, 5 skipped in 99.29 s; 26 serial
  graph qualification tests passed in 691.48 s. The first
  restricted-sandbox run exposed process-inspection/loopback denials and stale
  test fixtures; representative denied tests passed with the required host
  capabilities, and the grade and host-process expectations were repaired
  before the full successful rerun.
- `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright`,
  `scripts/check_module_imports.py`,
  `scripts/check_graph_projection_boundaries.py`, and
  `scripts/check_signal_routing.py` passed on the final tree. UI lint, type
  checking, and all 17 graph-decision component tests passed. One
  rejection-redelivery test needed Ruff formatting after an earlier gate and
  was formatted before the final gate.
- Independently reran UI decision tests, API decision/audit/denial tests, CLI
  create/start and legacy-routing tests, driver budget/routine failure tests,
  real candidate snapshot checks, SQLite unknown-node/reference append tests,
  patch target validation, typed rejection redelivery, a two-ready-node driver
  starvation test, a real worker→verifier prompt trace, a passing check after
  failed optional dependency setup, serialized verifier/unbound-check concurrency
  probes, and seven serial replay performance tests. The focused cases all
  passed after their corrections.
- An additional parallel slow-tier audit, excluding the separately gated timing
  file, produced 554 passed, 5 skipped, 3 failed in 846.69 s. Two failures
  were stale test fixtures: one expected a Codex-specific CLI graph error after
  all CLI graph configurations became unsupported; the other patched an edge
  into a completed worker. Both fixtures were corrected and independently
  passed with the new driver starvation case (3 passed). The third was an
  external `codex exec` smoke test whose runner exited with code 1; it was not
  repeated because it invokes a paid model. All three external CLI smoke tests
  now require explicit `ORCHESTRATOR_RUN_EXTERNAL_MODEL_TESTS=1`; without it,
  the file gives 3 skips under `--run-slow`. The exit-1 cause is unresolved.

The remaining partial and open rows are work items, not implied acceptance.

### Testing-methodology follow-up

The combined local `make test` gate passed after the methodology changes:
6,837 default Python tests passed (5 skipped), 32 selected graph qualification
tests passed serially, and 490 UI tests passed with lint and typecheck. Ruff,
Pyright, architecture boundaries, and enum drift checks also passed. The
qualification selection now audits critical cases and excludes known external
model tests. The exact GraphPanel decision request is exercised against a
seeded production FastAPI ASGI route, including approve, reject, stale replay,
and omitted-position responses. Details and remaining proof limits are in
`docs/dynamic-graph/testing-methodology-ledger-2026-09-24.md`.
