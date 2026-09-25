# Dynamic graph testing-methodology ledger — 2026-09-24

The corrective review found behavior failures that focused tests, mocked UI
responses, and a passing default suite did not detect. This ledger tracks the
test-method changes separately from the product fixes. A test is evidence only
for the boundary and behavior it actually exercises.

## Acceptance matrix

| ID | Requirement | Product-level proof | Gate proof | Current state |
| --- | --- | --- | --- | --- |
| T01 | A UI gate verdict must be accepted or rejected by the backend using the exact request built by the UI. | Exercise approve, reject, and stale-position requests through the real request serializer and API; assert status and audit facts. | The contract test is required in local and CI gates. | Validated for the rendered UI→in-memory ASGI boundary: exact approve/reject bodies return 200 and durable HUMAN events; stale repeats return 409, missing position 422. A live browser/network run remains separate. |
| T02 | The qualification gate must select new deterministic graph contract tests by declared behavior, without hand-editing a path list. | Add a marked case and observe the gate collect it; remove a critical case in a negative control and observe an audit failure. | Selection audit runs before the selected suite. | Validated: marker selection finds new cases; the collection audit anchors 11 critical node IDs and a narrowed collection exits 4 with missing-case errors. |
| T03 | Known external model calls and credentialed live tests must never enter an ordinary developer or CI test run. | Collect default and qualification suites and show that external cases are excluded; explicit opt-in remains possible. | Gate rejects selected `external_model` cases and excludes `tests/slow`. | Validated for current tests: known live tests are marked, 32 selected qualification cases contain no external test, and a temporary marked external case failed collection before execution. Future tests must be labeled correctly. |
| T04 | Critical interactions must be tested at the owning product boundary using real Git, SQLite, processes, and API validation. | Reproduce one-grant cache starvation, verifier prompt, post-exit writer, wrong-tree evidence, and check setup/result combinations through driver or execution paths. | Deterministic cases are in the required suite; process-dependent cases run where host capabilities exist. | Partial: driver and process-containment cases are required, but CLI graph work remains unsupported and no accepted successor is exercised while a detached writer is alive. |
| T05 | UI behavior tests and backend tests must both run in the shared project gate and CI. | A clean checkout installs dependencies and runs the UI decision tests plus backend qualification. | CI workflow and local target invoke those tests; a missing UI install fails rather than silently skipping. | Implemented and locally validated: `make test-ui` passed 490 tests with lint/typecheck; `make test` and pre-commit require it. The new CI workflow is structurally checked but has not run remotely. |
| T06 | Assertions must express intended behavior rather than preserving an implementation defect. | Each corrected review finding has a red behavioral counterexample and a verifier checks an actual request, run, or artifact; deliberately wrong outcomes fail a focused test. | A reviewer can trace each accepted behavior to its case and gate. | Partial: the check-success assertion, post-exit characterization name, and exact-checkout isolation test were corrected. Not every original finding has a deliberate negative control. |
| T07 | Slow and timing tests must run under a documented supported load and report flaky cases explicitly. | Replay limits pass serially; unrelated slow cases are inventoried and either made deterministic or kept as a separate reported audit. | Gate uses serial timing and never mistakes a passing selected subset for the entire slow tier. | Partial: serial qualification includes a 250→1000 region scale-ratio check and existing replay parity; the broad slow tier and remote CI timing remain unproven. |

## Working method

1. Start with the user-visible failure and its plausible counterexample. Name the
   exact boundary that owns the behavior before choosing a test level.
2. Make the behavioral test fail for the intended reason before changing
   production code. Reuse a case when it already tests that boundary.
3. Use real Git, SQLite, subprocesses, ASGI requests, and serialized UI requests
   as appropriate. A mocked return value cannot prove the downstream contract.
4. Keep timing tests serial. Keep paid model calls under explicit opt-in, separate
   from deterministic qualification.
5. Independently run the product path after the builder's focused suite. Record
   the exact command and observed artifact or status. Run the required gate on
   the combined tree, then reconcile this ledger and the corrective ledger.

Baseline before this pass: `make test` passed 6,834 default tests (5 skipped)
and 26 serial qualification cases; UI decision tests passed 17 cases when run
manually. Those counts do not close T01–T07 without their named proof.

## Final local validation

- `UV_CACHE_DIR=/private/tmp/task-world-uv-cache make test` passed on the
  combined tree with the host process-inspection and loopback capabilities
  required by existing integration tests: 6,837 default Python tests passed,
  5 skipped; all 32 selected graph qualification tests passed serially in
  783.76 s; UI lint, typecheck, and all 490 Vitest cases passed.
- The graph collection audit deselected 7,413 unrelated unit/integration cases
  while retaining its 11 required anchors. Its deliberate narrowed-selection
  and external-model negative controls failed before test execution as intended.
- Ruff check, Ruff format check, Pyright (0 errors), graph projection boundary,
  public module import, signal routing, and generated-enum drift checks passed.
- The exact-checkout test now creates and modifies a disposable Git repository,
  then proves the check imports the committed snapshot from its own temporary
  environment. It does not use Git against the main checkout.

The local gate is verified. The new CI workflow has not run on a remote host;
the full slow tier remains outside the required gate. T04, T06, and T07 retain
their stated product-proof gaps.
