# Architecture simplification follow-up ledger — 22 September 2026

This ledger tracks completion of the required follow-on work identified in
`architecture-simplification-follow-up-2026-09-22.md`. A row is complete only
after the production implementation has one owner, focused regression checks
pass, and the relevant product-facing path has been exercised.

| ID | Required behavior | Acceptance and product-real proof | Regression evidence | Status | Remaining gap |
|---|---|---|---|---|---|
| F01 | General submission obtains a fresh projection through a checked runtime dependency. | Managed planner submission completes through production dispatch; `_GeneralSubmissionRuntimeAdapter.read_projection` performs a fresh controller read and construction is statically checked without a protocol cast. | Planner-probe/dispatch coverage and Pyright. | Complete | None. |
| F02 | Typed decision rejection diagnostics survive runner-facing submission and stop non-correctable executions. | Budget exhaustion and delivery conflicts retain typed classifications. The durable delivery-conflict case reuses one trusted delivery identity with different content, invokes the stop hook, creates no accepted decision record, and recovers after a fresh controller is created. | `test_general_submission_coordinator.py` and `test_decision_recovery_crash_matrix.py`. | Complete | None. |
| F03 | Dispatch and lifecycle-command tests exercise their assertions with real injected dependencies. | Production dispatch tests reach cleanup, cancellation, idempotency, forwarding, recovery, and planner assertions; handler payload inspection matches `CommandInvocation`. | `test_graph_dispatch_on_output.py`, `test_lifecycle_command_payloads.py`, and the combined 165-test submission/dispatch/completion pass. | Complete | None. |
| F04 | Domain-invalid macro proposals reach controller rejection diagnostics rather than failing as malformed transport. | FastMCP routes domain-invalid arguments through the controller while transport-envelope validation remains at the adapter; Codex and FastMCP omitted/null/extra/required-field cases remain covered. | Macro MCP recovery integration coverage and graph MCP unit coverage. | Complete | None. |
| F05 | Normal and reattached general/advisory submissions share one staging algorithm. | Normal and reattached paths use `GeneralSubmissionOrchestrator`; the executor entry point is a thin delegate, the dead post-return block is gone, and the runtime adapter uses an injected reattachment callback rather than class-identity inspection. | Submission integration and dispatch tests plus caller inspection. | Complete | None. |
| F06 | Completion orchestration is owned by `completion.py` and depends on typed lower-level services, not executor callbacks. | `CompletionCoordinator` owns witness, payload integrity, finalization, and recovery behavior through typed `CompletionServices`; the four executor forwarding methods are removed. | Completion, recovery-dispatch, crash-barrier, and E2E pass: 48 tests. | Complete | None. |
| F07 | Maintained writers own node detail, checkpoint/snapshot, usage, and archival algorithms while callers retain transactions. | `GraphMaintainedReadModelWriter` owns the write algorithms and supplied-session work; store entry points retain transaction coordination. Node-detail packing moved with its writer owner, and append/rebuild, replay, authorization, rollback, and no-double-count behavior pass. | Writer integration plus projection closure; 75 focused writer tests, 809 projection tests, and a 20-test read-model follow-up. | Complete | None. |
| F08 | Presenter imports use the API facade and architecture documentation matches actual modules and compatibility surfaces. | The three cited tests import through `orchestrator.api`; architecture documentation identifies the ten canonical public modules and accurately describes `artifacts`, `graph_runtime`, the executor shim, and checker scope. | Module-import, projection-boundary, and signal-routing checks pass. | Complete | None. |
| F09 | Semantic repair fixtures satisfy the supported output contract and FR15 recovery readback remains available through maintained state. | FR08 fixtures declare required typed outputs, the illegal declaration case remains negative, and FR15 explicitly advances maintained archival state before readback. | FR08, FR14, FR15, and runner E2E acceptance pass: 36 tests. | Complete | None. |

## Baseline and pass log

The source review records the initial 22 September baseline. A fresh focused
baseline and each validated implementation pass will be appended here with the
exact commands and results.

- Focused baseline: `test_graph_dispatch_on_output.py` plus
  `test_lifecycle_command_payloads.py` produced 53 failures and 69 passes; the
  failures reproduce the controller fixture and handler-signature gaps.
- Product-boundary baseline: the planner probe and macro MCP callback both
  failed with the reviewed F01 and F04 causes.
- Opt-in FR08/FR15 baseline: 5 passed and 3 failed, reproducing the two obsolete
  semantic-plan repair fixtures and the unavailable final-blockers readback.
- F01–F06 focused submission/dispatch/completion pass: 165 tests passed. A
  separate completion/recovery/crash/E2E pass completed with 48 tests passed.
- F07 writer and projection passes: 75 focused writer tests and 809 projection
  tests passed; the post-extraction node-detail/read-model check passed 20 tests.
- F09 product acceptance: the FR08, FR14, FR15, and runner E2E files passed all
  36 tests.
- F02 durable conflict proof:
  `test_conflicting_delivery_stops_runner_without_new_effects_and_survives_restart`
  passed through production dispatch and recovery.
- Static validation passed with Ruff, Pyright, the graph-projection boundary
  checker, module-import checker, and signal-routing checker.
- The first post-implementation full default run completed 6,522 tests and
  exposed one outdated unit expectation, which was corrected. Its remaining
  12 failures were restricted to unavailable sandbox facilities: Darwin
  process inspection, dependency-index DNS, loopback socket binding, and an
  exact-checkout Git worktree permission. The final rerun is recorded in the
  progress audit rather than reclassifying those facilities as product passes.
- After the final F07 helper move, the default suite recorded 6,523 passes,
  13 failures, and 5 skips. Twelve failures were the same restricted-sandbox
  capability cases; the thirteenth was a mirror guard still inspecting the
  removed private store helper. The guard now imports the public
  writer-owned `lease_from_grant_payload`; its complete file passes 8 tests.
  The capability-dependent subset was rerun with process inspection,
  loopback sockets, dependency access, and Git metadata writes enabled; all
  13 collected tests in that bounded rerun passed.

## Independent confirmation — 22 September 2026

A fresh source review and test run confirm that the required F01–F09 findings
are resolved. The original review remains a historical record; the P3 design
candidates remain deferred.

Source inspection confirmed the fresh projection adapter and original typed
failure classification, a single general-submission staging implementation,
completion algorithms in `completion.py`, and maintained-write algorithms in
`maintained_writers.py`. The obsolete executor completion bodies and store
`*_in_transaction` implementations are absent. The submission compatibility
method is a 16-line delegate, and an AST check found no straight-line
unreachable block in dispatch. The presenter imports and architecture guide
now satisfy F08. FR15 uses the actual production archival-maintenance function
because its ASGI fixture does not run application lifespan tasks.

Fresh validation used `UV_CACHE_DIR=/tmp/task-world-uv-cache`:

| Command / selection | Result |
|---|---|
| `make test` | **6,524 passed, 12 failed, 5 skipped** in 123.66 seconds. All 12 failures reproduce the documented environment restrictions: two process inspections, eight loopback listeners, one dependency DNS lookup, and one Git metadata write. No F01–F09 product failure reproduced. |
| `uv run pytest --run-slow --run-e2e -n 0` with `test_graph_runner_e2e.py`, `test_graph_fr08_acceptance.py`, `test_graph_fr14_final_gate_acceptance.py`, `test_graph_fr15_acceptance.py`, `test_decision_recovery_crash_matrix.py`, and `test_graph_runner_recovery_dispatch.py` under `tests/integration/` | **58 passed** in 152.22 seconds. |
| `uv run pytest --run-slow -n 0` with `test_graph_read_contract_matrix.py`, `test_graph_api.py`, `test_graph_outbox_crash_points.py`, and `test_graph_outbox_durability.py` under `tests/integration/` | **99 passed** in 31.33 seconds. |
| Ten-file projection closure from AGENTS | **808 passed, 1 timing failure** while other suites were running. The record-heavy replay median was 1.434 seconds against a one-second limit. |
| `uv run pytest --run-slow -n 0 tests/unit/test_graph_projection_performance.py`, after the other suites finished | **3 passed** in 6.87 seconds. All 809 projection cases therefore passed across the closure run and isolated performance rerun. |
| `uv run ruff check src`; `uv run pyright` | Passed; Pyright reported zero errors, warnings, or informations. |
| Projection boundary checker; module-import checker on the three F08 test files; signal-routing checker on dispatch, completion, general submission, and maintained writers | Passed. |

The capability-dependent tests were not rerun with elevated permissions during
this confirmation. Their earlier successful rerun is recorded above; this
fresh restricted run is not presented as an entirely green full suite. No
application code or tests were changed during confirmation.
