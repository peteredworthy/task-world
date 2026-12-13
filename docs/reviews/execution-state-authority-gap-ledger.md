# Execution authority gap closure ledger

Scope: close the four findings from the 23 September 2026 review of
`execution-state-authority-plan-2026-09-22.md`. Work uses disposable graph runs,
SQLite, repositories and scripted runners; no live server or paid model run.

| ID | Required observable behavior | Acceptance and product-real proof | Final evidence | Status |
|---|---|---|---|---|
| G1 durable close | Staging commits an exact stop effect alongside snapshot publication; delivery and terminal observation are distinct facts. | Crash after stage commit before stop delivery; a new runtime finds the same request and either delivers it to its exact owner or records bounded recovery. Duplicate delivery does not send a second stop or change identity. Verify through controller, outbox dispatcher, runner and fresh SQLite. | Typed `runner_close_requested` owns a separate canonical outbox row. SQLite crash, replay, acknowledgement-loss and cross-run backoff cases pass. | Closed. |
| G2 restart writer fence | Recovery captures/restores only after the previous writer is proved gone. | Spawn a disposable child that survives runtime replacement; restart reconciliation must stop and verify the exact child or remain blocked, with no capture/restore or new lease while it can write. | Exact persisted process identity and shared in-process owner are fenced. The joined driver restart regression remains STOPPING without a new lease when identity cannot be inspected. | Closed. |
| G3 local conversation fence | OpenHands local cancellation joins the actual conversation worker before workspace authority transfers. | With a controlled real worker thread that continues briefly after pause, cancellation remains fenced until the thread exits; no write occurs after recovery starts. Exercise adapter through process owner. | OpenHands adapter retains and joins the real conversation worker; the integration test passes with the OpenHands SDK installed. | Closed. |
| G4 rejection admission | Only the current active run/lease/execution may charge an invalid-answer allowance; exact duplicate receipt lookup remains read-only. | A paused run, stale lease or retired generation sends a malformed semantic answer through the managed submit callback; no new rejection event/allowance is consumed. An active invalid delivery still charges exactly once. | Canonical command and managed callback admission tests pass for paused, stale and active attempts. | Closed. |

Baseline before edits: branch `codex/execution-state-authority` clean at
`44bfa997d`. `UV_CACHE_DIR=/private/tmp/uv-exec-authority-review uv run pytest
-n 0 tests/unit/test_graph_runner_boundary_commands.py
tests/unit/test_graph_process_ownership.py
tests/integration/test_decision_recovery_crash_matrix.py -q --tb=short`:
**80 passed in 29.09s** on 23 September. The previous review
ran four focused tests successfully and reproduced G4 at the pure command
boundary. These are baseline evidence, not closure evidence.

Pass log:

| Pass | Target rows | Builder evidence | Independent validation and product-real proof | Result / remaining gap |
|---|---|---|---|---|
| 1 | G1–G4 | Added ordered close/snapshot outbox rows, close-delivery workflow observation, restarted-process inspection, OpenHands worker join, and rejection admission. Builder evidence: 86 focused passed; 35 broader passed, 44 deselected; Pyright/Ruff/diff check clean. | Independent source/path validation found existing-DB unique-index breakage, active-callback close-dispatch race, missing-observation permissive recovery, and unfenced same-runtime recovery capture. G3 and G4 need product-real joined proofs. | Failed validation. G1 partial, G2 failed, G3/G4 implemented-unproven. Pass 2 must correct findings and rerun joined proofs. |
| 2 | G1–G4 | Kept old outbox unique index with a stable separate close effect ID, deferred any active local close owner, blocked missing process evidence, centralized physical writer fence before final/recovery capture, and added joined OpenHands/managed callback proofs. Builder focus across six files: 116 passed in 63.05s; Pyright 0; touched Ruff/format/diff clean. | Independent targeted rerun: 8 joined tests passed; G2–G4 behavior paths validated. G1 failed product readback: synthetic close outbox `event_id` has no canonical event, yet failed-effect support IDs and requeue causation expose it. Aggregate full gate stopped after 27 failures, 5,881 passes, 1 skip; code-related clusters include scripted capability fixtures, missing test runtime method, and synthetic outbox IDs, plus sandbox permissions for socket/process/Git tests. | Failed validation. Preserve G2–G4 proof; pass 3 must fix G1 canonical effect identity, update truthful fixtures, and reach a clean applicable full gate. |
| 3 | G1–G4 | Added typed canonical `runner_close_requested` event, one outbox row per event under the old unique schema, close-first row insertion, and a snapshot prerequisite check that holds through close backoff/failure. Updated only in-process scripted runner capability declarations and test runtime close recording. Builder evidence: broad target 106 passed, 9 deselected, 1 known sandbox Git permission failure; event/projection/outbox/Codex bundle 423 passed, 25 deselected after a fixture correction; Pyright 0 and Ruff/format/diff checks clean. | Fresh independent validation and full escalated gate pending. Existing-schema SQLite crash and close-backoff dispatcher tests passed in builder run. | Implemented-unproven; validate product readback, joined restart, and full gate. |
| 4 | G1–G4 | Closed four full-gate failures from pass 3: covered `runner_close_requested` in the canonical projection behavior matrix; marked the injected Codex transport and scripted submit runner as in-process owned; and filtered blocked snapshots in the outbox claim SQL so unrelated ready rows remain dispatchable. Added a real SQLite cross-run starvation and release regression. Builder checks: 183 focused passed, 5 deselected; 19 runner/recovery tests passed, 27 deselected; Pyright 0 and Ruff/format checks clean. | Independent validation and full gate pending. Pass-3 escalated gate before these edits: 4 failed, 6,598 passed, 5 skipped. | Implemented-unproven; run full gate and repeat fresh joined validation. |
| 5 | G1–G3 | A deferred close now consumes one bounded claim but lets the same outbox tick process another run's ready row. A real SQLite/frozen-clock test proves one close deferral plus cross-run progress within `limit=2`. The process-owner timing test accepts either exact-child quiescence result while still requiring verified exit, unrelated-process survival and no later writes. Moved file-state rejection and clarification recovery out of runner callbacks so capture occurs after `runner.execute` unwinds; a submission-session flag preserves rejection if the runner catches the callback error. Updated scripted file-state/activity agents with truthful in-process and close capabilities. Joined delayed-writer tests show no recovery event while the runner can still write after either callback, followed by recovery after exit. Builder checks: 26 touched-file slow tests passed; Pyright 0; touched Ruff/format clean. | Independent validator reproduced G2 with real SQLite and two executors sharing a registry: a durable `non_process_owning` observation let the replacement fence return while the old in-process task remained live and wrote later. `GraphRunDriver.recover()` redispatches outbox before runtime reconciliation, so the gap affects restart. | Failed validation. G2 cross-runtime registry owner must join before close/recovery capture or restore. |
| 6 | G2 | Added exact `GraphProcessRegistry.quiesce_execution` and joined it in the shared writer fence before inspecting persisted process identity. A replacement close outbox delivery now consults the shared owner even when stop delivery is recorded. The same owner task can complete its recovery only after its awaited runner call unwinds; an active callback is rejected. Joined SQLite regression uses two executors, a real shared registry, persisted `non_process_owning` observation, and an old runner that writes after cancellation begins: recovery stays pending until that write and owner exit, then outbox recovery completes. Builder evidence: 25 focused process/recovery tests passed; Pyright 0; Ruff and diff checks clean. | Full gate: 1 failed, 6,609 passed, 5 skipped. The managed capped planner cancellation path used `asyncio.shield(coroutine)`, which moved recovery into a separate task that the exact owner fence rejected. Independent validator also identified a restart driver path that caught a process quiescence error and continued to scheduling. | Failed validation. Pass 7 must drain owner recovery with exact delegated authority and fail closed before scheduling when prior writer identity cannot be proven gone. |
| 7 | G2 | The cancelled managed owner now registers one exact recovery cleanup task only after `runner.execute` unwinds and joins it through repeated cancellation. The local and shared process fences accept only that delegate; a live active runner still blocks capture. The production managed capped planner regression and an ownership test with repeated cancellation pass. Older slow recovery fixtures now establish a valid durable non-process runtime observation, settle canonical close, and witness completion before mismatch recovery through production controller/event/outbox paths. Builder checks: 14 focused cancellation tests and 20 slow recovery-dispatch tests passed; Pyright 0; touched Ruff/format clean. GraphRunDriver restart fail-closed correction and joined proof are being handled in parallel. | Fresh independent validation and full gate pending. | Implemented-unproven; validate both cancellation and restart paths together. |
| 8 | G2 | Reconciliation now proves the previous writer has exited for a durable `recovery_requested` attempt before classifying it as handled. It checks after same-runtime owner classification and before taking the worktree lock, allowing a shared owner to unwind without a lock deadlock. The joined restart regression with an uninspectable persisted writer passes; 49 graph driver/liveness integration tests pass with `--run-slow`. | Fresh independent validation passed 12 focused tests across G1–G4 and found no remaining source-path gap. The full default gate with OpenHands installed passed: 6,611 passed, 5 skipped. Pyright 0; Ruff, format, graph projection boundary, signal routing and diff checks clean. | Closed; no remaining finding in this review scope. |

## 23 September follow-up review of `0423a9e46`

The following four findings are separate from the earlier G1–G4 closure. All
work remains uncommitted in this worktree. No live server, live database, or
paid model was used. Process integration tests use disposable SQLite,
repositories, and subprocesses with host process inspection.

| Finding | Changed behavior | Component evidence | Joined and independent evidence | Status |
|---|---|---|---|---|
| R1 Codex close protocol | Every `turn/interrupt` path carries the active `threadId` and `turnId`; a JSON-RPC interrupt rejection is an execution error rather than a synthetic success. | `uv run pytest tests/unit/test_codex_server_transport.py`: 104 passed, 1 deselected; Ruff/Pyright clean. | Fresh gpt-6-luna reviewer checked the installed offline protocol schema, legacy/cancel paths, and malformed-interrupt regression. | Closed. |
| R2 writer/process ownership | Exact process identity, observed descendants, and the joined runner task are the owned resources in the clarified contract. Normal success records `exited` only after the exact reported process is gone; cancellation persists `process_tree_quiesced` after observed-resource cleanup. | Disposable subprocess tests cover normal exit, cancellation, missing metadata, uninspectable identity, and no late write from a known owned child after recovery. | The earlier reviewer reproduced a child that detached before observation and remained able to write. That remains a real limit of PID/descendant scans. | Scoped to runner-owned resources by the user's clarification; no claim is made for a previously detached child. |
| R3 canonical rejection budget | `stage_runner_submission` checks durable rejection exhaustion after active admission and after exact historical receipt handling, before emitting a new stage or close request. | Pure boundary regression persists two rejections and rejects a fresh third stage while preserving exact receipt readback. Focused builder run: 69 passed. | Managed submission plus real SQLite races a final durable rejection against a valid stage and verifies only a serial outcome. Independent reviewer found no production gap; the race test does not force one specific adverse ordering. | Closed, with deterministic adverse-order test still desirable. |
| R4 exact receipt retry | Coordinator and general/decision orchestrators identify an exact existing canonical receipt, including a stage-commit race, and return it without another stop delivery or budget charge. Payload conflicts still reject. | Focused coordinator tests: 17 passed. | Real SQLite/repository tests cover response loss after the 180-second deadline and overlapping exact callbacks; fresh gpt-6-luna reviewer traced staged, witnessed, finalized, recovery, stale-lease, and race paths and found no redelivery route. | Closed. |

Final gate record (host process inspection enabled):
`UV_CACHE_DIR=/private/tmp/execution-state-authority-uv-cache uv run pytest -q
--tb=short --show-capture=no` **6,624 passed, 5 skipped in 88.56s**. The
two-process crash-barrier test now records the scripted in-process owner's
exit witnessed by its test supervisor before replay; its targeted rerun
passes. `uv run ruff check .`, `uv run ruff format --check .`,
`uv run pyright` (0 errors), `uv run python
scripts/check_graph_projection_boundaries.py`, `uv run python
scripts/check_signal_routing.py`, and `git diff --check` all pass. These historical gates did not prove that a child detached before
observation had stopped. The current runner-owned resource scope is recorded
below.

## 23 September runner-owned resource scope correction

The user clarified: handle the runner's resources. The preceding detached-child
review correctly showed that PID/descendant scans cannot find a child that
detached before observation, but the earlier response turned that into a
blanket launch-time-containment requirement and disabled all production managed
runners. That interpretation was broader than the original plan and has been
removed. No Docker-backed mechanism is required by this scoped implementation.

Managed graph dispatch again accepts the declared `host_process` capability
for CLI and Codex Server and the joined `non_process_owning` capability for
OpenHands local. OpenHands Docker remains unsupported for managed graph work
because it declares no owned runtime observation. A host runner must report
its exact PID/create-time/command identity. A normal successful return records
`exited` only after that exact process is gone; the durable observation plus
the joined runner call permits completion witness and finalization. Cancellation
and recovery drain observed owned resources and join the runner task before
persisting `process_tree_quiesced` or transferring the workspace. Missing or
uninspectable identity and active owners retain the fence. An old staged
attempt with no durable joined-exit proof stays blocked rather than gaining a
witness on restart.

The joined disposable Git/SQLite host regression runs both CLI and Codex-style
runner identities through stage, exact close, process reap, one witness, and
one finalization. The restarted known-child crash regression proves the exact
observed writer stops before restore and cannot recreate its removed marker.
The detached/reparented-child regression now documents the limit explicitly:
a child that escaped observation is outside the runner-owned resource contract
and may continue writing. Neither `exited` nor `process_tree_quiesced` claims
to cover that child. This is a scope limit, not a certified teardown of all
descendants.

The recovery-dispatch fixtures use joined runner execution for physical
restoration; semantic retry tests exercise the controller policy with real Git
restoration. A terminal answer with a boundary mismatch now receives
`restored_boundary_mismatch` in current command handling and legacy replay.
FR-12 has joined-runner and prelaunch-orphan cases, retaining recovery-plan
event/API/callback readback without inventing a running owner.

Validation after this scope correction, using disposable state and host process
inspection:

- `UV_CACHE_DIR=/private/tmp/execution-state-authority-uv-cache uv run pytest
  -q --tb=short --show-capture=no`: **6,624 passed, 5 skipped in 101.02s**.
- `UV_CACHE_DIR=/private/tmp/execution-state-authority-uv-cache uv run pytest
  -n 0 --run-slow --run-e2e -q --tb=short --show-capture=no
  tests/integration/test_graph_runner_e2e.py`: **29 passed in 55.73s**.
- The joined CLI/Codex-style host, process ownership, and OpenHands unit
  regressions: **17 passed** with `-n 0 --run-slow --run-e2e`; the two
  liveness cases for lost process and missing metadata passed separately.
- Independent process-ownership review found no actionable gap within this
  scope; its focused checks passed (8 unit and 4 joined integration tests).
  Independent joined-lifecycle review also found no actionable gap; its
  recovery, FR-12, and authority regression bundle passed (26 tests).
- `uv run ruff check .`, `uv run ruff format --check .`, `uv run pyright`
  (0 errors), both permanent boundary scripts, and `git diff --check` pass
  after the final code and documentation edits.

## Explicit execution deadlines

12 December 2026

Run r259 used Codex Server with a ceiling of eight starts. The graph recorded
`runner_execution_budget_exhausted` at position 440 despite a lease renewal
about twelve seconds earlier. Both the supervisor and submission admission
read the deadline derived from the execution baseline.

| Requirement | Observed result using disposable Git, SQLite and an injected clock |
|---|---|
| A worker with a current lease can keep running without a wall limit. | With four renewals and no run budget, the same supervisor probe at 7,200 seconds went from one expiry and one runner exit to zero of each. Only the original driver remained. |
| A starts-only run can finish after two hours. | `test_live_execution_is_renewed_before_expiry_sweep` reproduced the rearm before the change. After two renewals the worker now stages once and records `finalized_accepted` once. |
| A configured cutoff still stops a worker. | `test_owned_driver_with_expired_baseline_execution_is_quiesced_and_rearmed` recorded one expiry and one runner exit at 180 seconds with zero expired leases. |

The pure [boundary tests](../../tests/unit/test_graph_runner_boundary_commands.py)
also cover submission exactly at the cutoff, strict duration validation,
policy caps and historical receipt retries after checkpoint restoration.
Historical baselines retain their duration. Replay derives the start from
the baseline timestamp even when an older event omitted its duration.
