# Graph / legacy lifecycle separation verification — 2026-09-25

**Historical verdict for the original separation commit: incomplete.** The findings below were reproduced against the earlier worktree. The completion follow-up at the end of this report supersedes that verdict and records their disposition.

Reviewed the uncommitted implementation in `/Users/peter/code/task-world/worktrees/graph-legacy-lifecycle-separation`, branch `codex/graph-legacy-lifecycle-separation`, based on `ce6b8d10cd4ba08abb675f2a051f628f79e50d2f`. The main checkout still contains the old lifecycle bridge. This review did not modify implementation files or the live database, start a live server, or invoke a model runner.

1. **[P1] Startup retention can delete an active graph's worktree using stale legacy state.**

   [Startup cleanup](/Users/peter/code/task-world/worktrees/graph-legacy-lifecycle-separation/src/orchestrator/api/app.py:464) builds its terminal-run timestamp map from `Run.status` and `Run.completed_at` without selecting the lifecycle owner. Graph resume deliberately leaves those legacy fields unchanged. A historically failed graph can therefore reopen successfully while retaining an old FAILED row and completion timestamp. On startup, [WorktreeManager.cleanup_expired](/Users/peter/code/task-world/worktrees/graph-legacy-lifecycle-separation/src/orchestrator/git/worktree.py:837) then force-deletes the active graph's checkout once that timestamp exceeds retention.

   Independent reproduction used a disposable SQLite database, real API resume, the real signal consumer, and a real Git worktree. With a historical FAILED row dated 60 days ago and 30-day retention, resume returned 202 and GET returned `active`. Applying the exact startup selection to the real cleanup method removed one worktree; its directory no longer existed. This exercises the selection and deletion, not the entire application lifespan. The implementation ledger acknowledges completed graph worktrees failing to expire, but misses this destructive inverse case.

   Required correction: derive graph retention eligibility and terminal time from graph lifecycle/finalization evidence. Keep legacy selection confined to legacy runs. Prove that stale terminal rows cannot cause deletion of active, paused, stopping, or finalizing graphs, and that completed graphs with DRAFT compatibility rows can expire normally.

2. **[P1] Graph resume silently ignores the requested runner and configuration.**

   [The graph resume branch](/Users/peter/code/task-world/worktrees/graph-legacy-lifecycle-separation/src/orchestrator/workflow/signals/consumer.py:1387) accepts the graph transition and arms the driver, then returns before the runner/configuration update performed on the legacy path. The API and service still accept and enqueue these fields. The obligation is marked applied even though the requested change never occurred.

   Independent reproduction: a paused graph used `codex_server` with `{"model":"old-model"}`. POST resume requested `cli_subprocess` with `{"command":"codex","model":"new-model"}`. The real route returned 202. After consumption, an injected observation callback at the driver boundary saw the original runner/configuration; GET returned the same original values, status `active`, and there were no pending obligations. No model transport was used.

   Required correction: apply supported runner/configuration changes through a neutral metadata operation before arming graph execution, with replay-safe behavior. Preserve explicit runner selection, including replacement of a retired runner. Audit `resume_strategy` and preparation for the same early-return problem; unsupported options should be explicitly rejected rather than silently acknowledged.

3. **[P2] Graph pause readback loses the cause and error detail.**

   [The consumer](/Users/peter/code/task-world/worktrees/graph-legacy-lifecycle-separation/src/orchestrator/workflow/signals/consumer.py:1551) does not pass the pause payload into the graph pause transition. [The lifecycle view](/Users/peter/code/task-world/worktrees/graph-legacy-lifecycle-separation/src/orchestrator/graph_runtime/lifecycle_view.py:228) substitutes `graph_paused` and does not recover the accepted pause's error detail. Operators lose the reason needed to diagnose a stopped run.

   Independent reproduction enqueued a production `WorkflowService.pause_run` with reason `graph_driver_crashed` and error detail `runner transport disconnected`, consumed it, and read the real GET endpoint. It returned `{"status":"paused","pause_reason":"graph_paused","last_error":null}`. The input remains in signal history, but ordinary product readback no longer exposes it.

   Required correction: retain graph-owned pause reason/error evidence and project it into public readback. Prove error visibility across restart and replacement/clearing after subsequent lifecycle transitions, without restoring legacy-row authority.

4. **[P2] Two slow recovery tests still assert the retired workflow lifecycle.**

   Independent focused execution produced **70 passed, 2 failed**. The failures are [test_resume_blocks_dead_lease_until_recovery_is_differentiated](/Users/peter/code/task-world/worktrees/graph-legacy-lifecycle-separation/tests/integration/test_graph_startup_recovery.py:275), which expects a PAUSED workflow row, and [test_resume_after_clean_completion_is_idempotent_noop](/Users/peter/code/task-world/worktrees/graph-legacy-lifecycle-separation/tests/integration/test_graph_startup_recovery.py:331), which expects a COMPLETED workflow row. Both actually retain DRAFT, as the new separation intends.

   These failures are obsolete assertions, not evidence that graph execution should write the legacy row again. Update them to prove graph/public lifecycle behavior; the recovery case must drain the durable pause signal before asserting an applied pause. Preserve the existing lease-revocation and no-redispatch assertions. The file is marked `slow` and is not graph qualification, so the reported passing `make test` gate does not cover these failures.

The central separation is real: graph driver outcomes no longer advance legacy lifecycle methods; graph policy and durable graph intent determine control; explicit operator identity replaces the old reopen marker; finalization has separate durable Git receipts. The passing focused tests cover acceptance rollback/replay, product readback, finalization preconditions, mixed legacy/graph operation, driver behavior, routing, startup, and boundary enforcement. These are appropriate independent mechanisms; the remaining retention path violates their ownership boundary.

Independent checks:

```sh
UV_CACHE_DIR=/private/tmp/task-world-separation-review-uv uv run --no-sync pytest -n 0 --run-slow \
  tests/integration/test_graph_lifecycle_acceptance.py \
  tests/integration/test_graph_lifecycle_product_readback.py \
  tests/integration/test_graph_finalization_preconditions.py \
  tests/integration/test_mixed_lifecycle_independence.py \
  tests/integration/test_graph_run_driver.py \
  tests/integration/test_graph_startup_recovery.py \
  tests/integration/test_graph_run_start_routing.py \
  tests/unit/test_graph_lifecycle_boundaries.py -q --tb=short
```

Result: 70 passed, 2 failed in 130.36 seconds. `uv run --no-sync python scripts/check_graph_lifecycle_boundaries.py` and `git diff --check` passed. The static checker therefore does not catch the retention dependency or the two product regressions. No full-suite or paid-runner verification was performed in this review. The three independent probes used only disposable state and scripted observation at injected boundaries.

Acceptance requires fixing the three observed behaviors, updating and passing the recovery tests, and adding regression proof through the corresponding API/signal/Git paths before rerunning the repository gates. Do not restore graph-to-legacy status mirroring to make the failures disappear.

Commit preparation follow-up: finding 4 was corrected before committing. Recovery now proves pending stop, drains the real signal consumer, then asserts canonical/public pause and an unchanged DRAFT compatibility row. Clean completion asserts graph/public completion and an unchanged DRAFT row. Both tests were added to graph qualification; the startup recovery file passed all 3 tests. Findings 1–3 remain open.

## Completion follow-up — isolated current-main worktree

Branch `codex/graph-legacy-lifecycle-completion` began at local main `d89e7809a`. The completion ledger records F1–F4 and the refreshed R1–R10 statuses. Independent Builder/Validator passes first reproduced all three product defects at their owning boundaries, then exercised the corrected paths with disposable SQLite, Git, ASGI REST, durable signals, a real `GraphRunDriver`/`GraphDispatchExecutor` and scripted agents. No live application database, live server, or paid model runner was used.

| Original finding | Disposition and product evidence |
| --- | --- |
| 1. Unsafe graph retention | Fixed. Startup cleanup rechecks canonical graph lifecycle and valid accepted-tree finalization receipt time under a database write transaction before Git deletion; legacy runs keep their terminal-row rule. In actual app lifespan, a 60-day FAILED compatibility row did not delete a reopened active graph's real worktree/content under 30-day retention. Reopen between worktree enumeration and final check also survived. Paused, stopping, finalizing, finalization-failed, failed, and unresolved graphs retained their worktrees. A genuinely finalized graph with a DRAFT row and an old legacy completed run both expired through real Git deletion. Failed but resumable and failed finalization graph work remain retained by policy. |
| 2. Ignored resume options | Fixed. Serialized POST `/resume` persisted a signal; `SignalConsumer` prepared the worktree, committed an `AgentChangedEvent` for requested runner/configuration, accepted graph resume, and armed production `GraphRunDriver`/`GraphDispatchExecutor`. An injected scripted worker observed the requested CLI runner/model at execution; GET agreed. Config-only and explicit empty config, retired-runner replacement, missing-checkout recovery, preparation failure/retry, duplicate delivery, and a fresh consumer after metadata commit all passed. No-change resume leaves metadata alone and repairs a missing/stale graph checkpoint. Graph `reset_worktree` is rejected at REST/service/consumer boundaries; rendered graph UI omits reset, legacy UI and CLI retain their supported strategy contract. |
| 3. Lost pause diagnostics | Fixed. A graph-owned typed pause transition stores reason and optional error detail. Actual driver crash and serialized pause requests reached the real consumer and fresh API/Click readback with `graph_driver_crashed` and their originating detail; rendered Run Detail showed it. Duplicate PAUSE emitted no extra transition. Later error pause replaced the cause, manual pause cleared or displayed its own supplied detail, and a subsequent canonical `fail` returned its new reason with null pause reason. A blocked stop exposes its current quiescence error without resurrecting an older blocked activation error. |
| 4. Obsolete recovery assertions | Corrected before this follow-up; explicit `--run-slow` startup recovery file now passes 3 tests, with graph/public lifecycle assertions and unchanged DRAFT compatibility row. |

The final `make test` gate passed: **6,882 default tests passed, 5 skipped; 8 serial graph timing tests passed; 35 other graph qualification tests passed; 498 UI tests passed**. UI lint and typecheck passed. The affected slow startup recovery file passed **3** separately. Independent final validation passed 35 focused product/cross-boundary tests, and the graph lifecycle boundary checker now rejects synthetic retention and runner-before-arm violations.

Gate iteration preserved failing-check ownership: an initial sandboxed full run had process-inspection and loopback-socket permission failures, so the full gate was rerun with those permissions. That run exposed two no-change resume checkpoint failures, fixed by skipping runner metadata persistence when no change was requested. The next qualification run exposed a historical assertion for the generic `graph_paused` label; the product now correctly reports `graph_blocked`, and the corrected assertion passed alone and in the full gate. No checks were skipped, suppressed, or bypassed.

Historical finalization receipts without accepted-tree evidence remain explicitly blocked for operator repair. This is the documented compatibility limit; the completion pass neither inferred missing evidence nor added a schema migration. The final commit runs the repository hooks; its outcome is reported with the commit.
