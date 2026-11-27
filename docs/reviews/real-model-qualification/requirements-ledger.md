# Real-model qualification prerequisites

This ledger preserves the initial deterministic prerequisite work. Later user-authorized model experiments and their stopped outcomes are recorded in the dated real-model result reports and the qualification walkthrough. Statements below about no model launch apply to that initial phase.

Target (2026-11-12): close execution limits, frozen evaluation fixtures,
independent correctness checks, and runner process ownership so the five-case
decision-v1 card can pass an API-only preflight. This implementation does not
launch paid model evaluation or change the database format.

Working checkout: `/Users/peter/code/task-world/worktrees/graph-only-cutover`,
branch `codex/real-model-qualification`.
Baseline inventory: `/private/tmp/qualification-gaps-baseline-20261112.json`.
Preserve existing behavior for ordinary runs that omit an evaluation budget.

| ID | Functional requirement and acceptance | Implementation | Product-path proof | Regression evidence | Status / remaining gap |
| --- | --- | --- | --- | --- | --- |
| Q1 | Durable run-wide runner-start, rejected-answer and time limits enforce the approved ceilings across repair, recovery and restart; API rejects invalid limits; exhausted runs cannot dispatch or accept late completion. | Strict shared budget, canonical accounting, transactional admission, absolute deadlines and actual-start hooks. | Actual driver rejects expired submissions, late finalization, extra repairs and new answers after exhaustion; held SQLite writer cannot delay physical cancellation. | Default gate and focused runtime regressions pass. | Validated. |
| Q2 | Owned runner turns remain owned through adapter completion and cancellation; deadline/cancel drains runner and its reported OS resources before releasing checkout or recovery. Unknown identity/quiescence must refuse reuse. | Joined registry cancellation, mandatory bounded identity observation, durable post-cleanup resource receipts and independent exact-root inspection. | Real TERM-resistant process, blocked cancellation hook, repeated cancellation, post-root-exit adapter work and exec identity change probes pass. Missing, live or unknown settlement refuses. | Independent 52-case runtime selection and graph qualification pass. | Validated within the September 25 reported-root contract. |
| Q3 | Five frozen cases contain actionable model-facing repository/task inputs, immutable hashes and bounded budget/model assignments. Independent preflight rejects changed/missing inputs and mismatched card identity before any runner starts. | Version-2 fixtures freeze source bytes/modes, CASE_SPEC, protected commands, Agent instructions, arm and bounded single-use batch authority. Exact physical input inventory and preparation receipts. | Public API creates all five cases; changed/ignored/extra inputs, changed Agent instructions, replay and stale authority refuse. Display-only Agent rename remains valid. | Evaluation API, authority and worktree tests pass. | Validated. |
| Q4 | Protected independent oracles bind the exact accepted products and causal correction/amendment/verifier-negative evidence. Tampered checks and irrelevant failures cannot qualify a case. | Protected isolated commands plus exact Git-object and canonical causal-record checks; strict substantive mismatch diagnostic for the negative case. | Five public API oracles pass. Adversarial unrelated failures, contradictory diagnostics, missing correction lineage, amendment refinement or dependency binding refuse. | Independent artifact replay, real protected subprocesses and full gates pass. | Validated. |
| Q5 | End-to-end no-model proof follows the evaluation API/CLI path, exercises all five fixtures and negative preflight, and reports exact budgets, owned resources and outcomes. Required checks pass; current docs reflect the implemented contract. | Public manifest/preflight/result/record/batch routes and CLI probe; durable ordered verdicts and batch stop. Architecture and rollout documentation updated. | Five passing cases: 43/80 starts, 0/160 rejected answers, zero owners. Failed/cancelled batches stop ordinary API starts across fresh process restart; expired readback remains available. | 6,530 default Python tests, 247 graph qualification tests and 516 UI tests pass; static gates pass. | Validated; actual model reliability remains unmeasured. |

## Pass record

- Baseline source checkout was clean; all 3,929 tracked source files matched
  the main checkout. Ledger created before implementation.
- Restored locked disposable dependencies to
  `/private/tmp/task-world-qualification-venv`; the former temporary environment
  no longer contained pytest after a host restart. No dependency changes.
- Baseline: **68 passed / 3 skipped**, 20.39 seconds. Foreground command:
  `UV_CACHE_DIR=/private/tmp/task-world-uv-cache UV_PROJECT_ENVIRONMENT=/private/tmp/task-world-qualification-venv uv run --no-sync pytest --run-slow -m 'not external_model' -n 0 --timeout=180 -q tests/unit/test_graph_execution_budget.py tests/unit/test_graph_process_ownership.py tests/unit/test_reliable_plan_evaluation.py tests/integration/test_graph_post_exit_process_ownership.py tests/integration/test_graph_execution_process_authority_regressions.py tests/integration/test_recovery_model_phase_probe.py`.
- The three skipped tests were opt-in local process e2e cases. Reran their file
  with `--run-e2e`: **3 passed**, 4.16 seconds. Combined baseline: **71 passed**.
- Root preparation counterexample failed for the intended reason: a run with an
  unissued evaluation marker and an existing checkout returned `prepared=True`.
  `tests/integration/test_evaluation_worktree_preparation.py` retains this
  start/resume-boundary regression. Pending the shared authority helper.
- Root hook is now implemented before all worktree preparation early returns
  and after routine-file copying, using an injected UTC clock. The shared
  validator now turns malformed or unissued authority into a domain refusal.
  Focused start/seed verification: **5 passed**, 2.38 seconds. The ordinary
  stale-base refusal/override and matching/advanced source behavior still pass.
- Independent review found and reproduced two additional requirements for this
  pass: keep registry ownership while a concurrent cancellation hook remains
  pending, and inventory physical frozen inputs (including ignored files)
  rather than trusting Git status. Builders are closing both counterexamples.
- Worktree/scaffolding verification now passes **21 tests**, and the broader
  existing Git worktree selection passes **34 tests**. `WorktreeInfo.created`
  distinguishes trusted new metadata from reuse. Only a fresh bound checkout
  mints an exact preparation receipt; frozen embedded cases skip local routine
  discovery/copying. Ordinary cases preserve their original behavior.
- Existing runner adapter regression selection: **116 passed**, 8.70 seconds.
- First coherent five-case API proof (scripted, no model transport):
  `/private/tmp/qualification-five-case-probe-20261112-3/case-results.json`.
  All protected API oracles passed: single-batch completed (7 starts), dependent
  completed (10), correction completed (10), amendment completed (9), negative
  paused with required failed-verifier/escalation evidence (7). Total **43/80**
  starts, **0/160** rejected answers and zero leftover owners. Invalid config
  returned 422, corrected same-grant create 201, consumed replay 409.
- Independent reader reopened that exact database without a consumer or runner
  and read all five passing results after the batch admission deadline.
- At the intermediate proof, Q5 still needed a server-owned aggregate result/stop-policy gate. The then-current
  scripted client stops on a failed verdict, but that alone does not prevent an
  ordinary manual API start of a later case. The next correction adds durable
  server-computed case verdicts, canonical case order and a retained batch stop.
  This was closed by durable verdicts, ordered ordinary admission and retained
  batch stop, independently proven across a separate Python process restart.
- No paid model call is authorized by this task; implement and qualify prerequisites
  using disposable real Git/SQLite state, scripted collaborators and subprocesses.
- Planner must reconcile superseded September status notes against current code;
  do not reintroduce retired execution modes or broad process-containment demands
  without a concrete ownership failure requiring them.

## Final acceptance

All Q1–Q5 prerequisites are validated. The final version-2 public proof is
`final-api-proof.json`; `independent-validation.md` and
`independent-evidence.json` retain the separate validator's observations.
The earlier `initial-api-proof.json` remains explicitly intermediate evidence.
The final 43-file source/test manifest is `source-manifest.json`, combined SHA-256
`3400c6a4a7eeadd2b84538b80abeeed594aa00186c6451f755a2d21adb99e5cf`.
The six protected fixture/oracle/settlement sources were unchanged throughout
the final public proof and independent acceptance.

Required gate components completed in the foreground:

- Default Python suite: **6,530 passed, 4 skipped**, 86.52 seconds.
- Graph qualification: collection audit passed; **8 serial timing tests passed**,
  then **239 parallel tests passed**, 456.27 seconds for the parallel selection.
- UI: lint and TypeScript checks passed; **69 test files / 516 tests passed**.
- Ruff, formatting, strict Pyright, module imports, signal routing, enum,
  whitespace, graph projection, lifecycle and transition ownership gates passed.

The first combined gate exposed missing explicit unmanaged-dispatch guards;
the production correction passed 124 focused dispatch and 105 managed tests,
then the complete default suite. The next parallel graph run exposed a
10-second test hang guard during healthy joined workspace cleanup. It now uses
the existing related-test 30-second hang guard, retaining every behavioral
assertion. Its entire nine-test file and the complete graph/UI gate rerun pass.
The final change after the green default suite was only that test hang guard;
these component results do not claim a single unbroken `make test` invocation.

The full API proof uses disposable real Git/SQLite state, scripted adapters and
actual protected subprocesses. It makes **zero model transport calls** and does
not establish a real-model reliability rate. Production process ownership covers
the awaited adapter and its exact reported roots; deliberately detached,
unreported descendants remain outside the supported contract.

## Delivery verification

The verified delta was applied to `/Users/peter/code/task-world` after checking
every destination against its original baseline or the exact tested contents.
All 43 source/test/example hashes match the tested manifest. Existing unrelated
checkout contents were preserved; no Git command ran in the main checkout.

The fleet API reported zero runs before restart. The old serving child's PID,
birth, command and process group were verified before graceful termination.
The normal supervisor then started the updated main checkout. Its identity is
verified live and its serving child is healthy. `/health`, the empty fleet and
the new evaluation manifest all return HTTP 200. The served manifest contains
the five version-2 fixtures and the same protected oracle hash as final proof.
The card hash is environment-specific because it binds protected executable
paths; the main checkout's card must be used for future preflight.

No evaluation authority was issued and no model was launched against the live
application. Delivery and bounded live-readback evidence is retained in
`delivery-verification.json`.
