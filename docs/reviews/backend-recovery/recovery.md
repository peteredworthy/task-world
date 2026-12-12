# Backend restart evidence · 11 December 2026

The [R1–R3 process tests](../../../tests/integration/test_graph_commit_process_restart.py) use authenticated Uvicorn servers, an isolated home directory, temporary SQLite, committed routine files, disposable Git repositories and the production signal consumer. The supervisor sends SIGKILL to the server process group and waits for exit before starting another server. The test sends no resume request. All IDs below belong to disposable runs.

```sh
uv run pytest -q -rP --run-slow -n 4 --dist load -m graph_qualification tests/integration/test_graph_commit_process_restart.py --tb=short
```

Seven cases passed in 75.66 seconds. Each launch returned 201 on `POST /api/runs` and 202 on `POST /api/runs/{id}/start`. The observer followed `GET /api/runs/{id}`, full paginated graph events and filtered activity. Completed cases reported empty pending actions and scheduler queues, zero active, expired or suspended leases and no gate or semantic workspace issues. Repeating the event read after these GETs returned identical history.

After each of 16 process stops, an independent engine opened the test database. The production recovery reader loaded the checkpoint and any later events without writing a new checkpoint. Its projection matched a fresh replay of all retained projection events. Replaying the full envelopes separately gave identical leases, execution attempts and pending clarifications. Full envelopes preserve additional bodies by design.

| [Case](../../plans/backend-recovery/acceptance.md#recovery-and-diagnosis) | Run ID | Server PIDs | Observable outcome |
| --- | --- | --- | --- |
| R1 · Delivery | `85f7033e-e09c-414d-8883-5ddd311480ed` | 95857 → 96137 → 96431 → 96879 | Binding, accepted patch and revision cuts at 47, 101 and 170 events. Final result at 383 events exactly matched independent replay. |
| R1 · Witnessed submission | `0d6ef882-d052-4b7c-98e5-1d24d1b4c926` | 95851 → 96102 | One worker, one verifier, two callbacks. Committed `graph-finalized.txt` containing `accepted` in `d7aeb9d54091999456f3e378b4a450b5be1e599a`. |
| R2 · Exited before cleanup | `d55600e9-0499-42c3-adc0-02511dca35dd` | 95852 → 96061 | The check child exited while the server was stopped. Group 96037 and its checkout settled before a new execution. Exactly one accepted observation. |
| R2 · Still alive | `a088d145-be78-4338-a2aa-daefc2f3b56a` | 95850 → 96062 | The new server reported waiting for group 96048. Its checkout remained intact and the invocation counter stayed at one. After exit the replacement published once. |
| R3 · Branch replaced | `0da7980d-7081-419c-a169-647d62f65719` | 96414 → 96800 | `finalization_failed` with a branch diagnostic. HEAD stayed at `a6bff3a75900b23fe537cc848bb9c6228544414d`. |
| R3 · Tree replaced | `785b5ed9-622d-46c9-ace3-d6b7ab510952` | 97519 → 97719 | `finalization_failed` with a tree diagnostic. Dirty accepted bytes did not advance the foreign HEAD `62626a909a7c2b2e9012ebe4ce6a33cd054aa5c7`. |
| R3 · Commit intact | `472eb37c-5e0a-40a6-ae52-5fe00cd46409` | 96284 → 96695 | `completed` with one durable request and one receipt. The requested parent, branch and accepted tree matched commit `53b5e3fcb60edcf7034769820a25f6ff78eeaa76` before and after restart. |

## What changed

**R1 covers four interruptions.** The app composition root can pass an injected crash barrier to the existing graph runner. In the fixed control the supervisor stopped execution `exec-e9a2766fffd345e596fa5d4e38372121` after `runner_completion_witnessed` and before `runner_execution_finalized`. The replacement retained the event prefix and finalized the same execution exactly once.

The delivery case received a 201 grant through `POST /api/runs/reliable-plan-qualification` with `coding-v1` and used the shipped `feature-delivery` YAML at temporary routine commit `fbc9fec8fdbbc7096e77c6c4f7cfb0960a1d9867`. The first server stopped after binding inventory to `program-plan-1`, before staging a planner answer. The next two stopped after transaction commit, before acknowledgement of the first expansion and the verifier's revision decision. Across replacements every observed event prefix remained unchanged. The graph accepted two distinct expansions, opened one revision and created each writer once. The public verdict was `passed`. Commit `13c309e9bd0a71b0e3e629eb70fd39289535ca2f`, recorded tree `af202363900c31aea2c38f2789b4db352c056199`, contains `base.txt` with `base-ok` and `dependent.txt` with `dependent-ok`. A separate fresh public projection reader observed position 383 in the stopped database.

**R2 reproduced two incorrect pauses.** The first restart required operator recovery despite positive settlement. A still-live command could also trigger an immediate pause. The [check owner](../../../src/orchestrator/graph_runtime/check_ownership.py) waits only for the recorded supervisor PID, creation time and command digest, bounded by its original timeout. The existing process-group and owned-checkout checks still apply. [Restart reconciliation](../../../src/orchestrator/graph_runtime/dispatch.py) supplies the exact settled check execution to the [recovery decision](../../../src/orchestrator/graph/commands/records.py). Recovery publishes a bounded `check_workspace_settled` retry within existing attempt limits. Ambiguous preparation or removal retains ownership. Both process cases reran a deterministic observation through the check supervisor because no output had been accepted. `GET /api/runs/{id}/graph/result` returned `{"names":["observed"]}` with zero agent starts. The [built-in check regressions](../../../tests/integration/test_graph_check_restart_ownership.py) separately exercise commands, dependency installation and interrupted Git operations.

**R3 reproduced two false successes.** A temporary post-commit hook held Git after the ref update. The initial API exposed a request and zero completion receipts. Before the correction both replacement cases reported `completed`. The [finalizer](../../../src/orchestrator/workflow/graph_finalization.py) now checks the expected branch, the committed tree, the sole parent and the requested commit subject before recovering a missing receipt. A different committed tree stops recovery before staging. Both refusal cases retained their original request, recorded one failure and emitted zero completion receipts. The source branch stayed unchanged.

## Additional checks and limits

The following selection passed 42 tests in 39.18 seconds.

```sh
uv run pytest -q -n 3 --dist load --run-slow --timeout=150 tests/integration/test_graph_crash_barriers.py tests/integration/test_graph_check_restart_ownership.py tests/integration/test_graph_finalization_preconditions.py tests/integration/test_graph_lifecycle_product_readback.py tests/integration/test_graph_outbox_crash_points.py tests/integration/test_graph_run_driver.py tests/unit/test_graph_commands.py -k 'test_graph_crash_barriers or test_graph_check_restart_ownership or test_graph_finalization_preconditions or finalization or finalizes or accepted_tree or agent_died or retry_basis' --tb=short
```

The graph agents use scripted responses in each server. The staging proof counts runner starts and accepted effects. Provider billing, paid transport and release reliability remain unverified. The temporary targets omit a Python project manifest, so optional worktree UV setup warns and the probes use the test interpreter. An earlier stopped-run read in the development loop reported a stale checkpoint. The cause was not isolated. The full rerun above passed, including the separate check of position 383. No live operator state or model service was used.

## Final source reruns

The [R1 release receipt](release/current/R1-c9ac6256c4f65cc601a71b1c279e317fee73df79ef49f8506fb2a9e25fc7b57b.json) records two subsequent multi-stop deliveries. Run `403b44d1-a5b6-48de-a668-1954e5dc5179` stopped at positions 47, 101 and 170 and finished at 381. Run `d1490fdc-09e9-413d-bb91-52aecfcca89e` stopped at 47, 101 and 169 and finished at 380. Both recovered without a resume request and committed tree `af202363900c31aea2c38f2789b4db352c056199`. The test checks each history against its own replay. Independent process runs can have different event counts.
