# Independent validation — graph-only cutover

Validator production access is read/test-only. All harness data is under `/private/tmp/graph-cutover-validator`; the actual development database and journals have not been changed by this validator. Python commands use `UV_PROJECT_ENVIRONMENT=/private/tmp/task-world-graph-only-venv UV_CACHE_DIR=/private/tmp/task-world-fleet-uv-cache uv run` from the cutover worktree. No paid model or actual runner transport was used.

## Independent gap and correction

Before the correction, this format-1 record imported and committed **one operational run**, despite its embedded legacy routine:

```json
{"format_version":1,"position":1,"aggregate_id":"laundered","event_type":"run_created","timestamp":"2026-10-27T10:00:00Z","payload":{"run_id":"laundered","event_type":"run_created","timestamp":"2026-10-27T10:00:00Z","routine_embedded":{"id":"legacy-routine","name":"Legacy","execution_mode":"legacy","steps":[]}}}
```

Observed output: `IMPORTED legacy embedded routine 1`. The boundary was `db.format.validate_stored_event`: validating `RunCreated` alone left its nested routine as an arbitrary dictionary. Reported to root; a fresh correction builder now validates supported semantic metadata and nested `RoutineConfig`. Fresh correction validation is independently owned by another validator, plus the post-correction product checks below.

## Live API and Chrome proof (G1, G4, G5, G6)

The disposable API runs production `create_app` routes on **127.0.0.1:8011** and Vite UI proxies to it on **127.0.0.1:5178**. The harness performs production database initialization/journal validation, explicitly disables background model dispatch, and uses production graph controllers, stores, a real disposable Git repository and scripted runner injection for state setup. Archival read models are advanced through `advance_graph_archival_maintenance_once`. This is real HTTP and Chrome proof, not stubbed API responses.

- `POST /api/runs` with `execution_mode: legacy` returned **422**, `Input should be 'graph'`.
- **52** graph drafts were created through real `POST /api/runs` calls with a valid embedded routine and operator-selected `cli_subprocess`. Each returned **201**.
- `GET /api/runs/{id}` observed: `validator-draft` **200/draft**; `validator-active` **200/active**; `validator-paused` **200/paused**; `validator-terminal` **200/cancelled**; `validator-clarification` **200/paused**; `validator-approval` **200/active**. Pausing/cancelling used both production graph lifecycle transitions to reach quiescent paused/cancelled.
- Former-retirement ID **04818168-f301-4f0b-b755-ed9c4badf901** is an ordinary graph draft, listed and read **200/draft**.
- A deliberately damaged initialized current graph had its canonical graph history and summaries erased while retaining current checkpoint evidence. Fleet returned its status as **unknown**, `running_count: null`, `status_complete: false`, `unknown_attention_count: 1`, `attention_complete: false`. Its detail returned **503**. It was not fabricated into a draft or zero pending actions.
- Fleet had **60** rows: every **59 valid** listed graph run returned **200** from its detail endpoint; the intentionally corrupt row returned the explicit **503** above. Exact HTTP results: `/private/tmp/graph-cutover-validator/live-api-result.json`.
- Composed API search/routine name + case-insensitive project + draft status + limit 1 returned **52** matches, `has_more: true`; offset 51 returned one final row and `has_more: false`. Fleet-wide running count remained unavailable even with a draft-only filter, because the damaged graph remained in the wider fleet.
- Chrome displayed `Running across fleet: unavailable`, status-count uncertainty and `Decision status unavailable for 1 run`. Search found the approval. URL filters (`search`, `status=draft`, `project=VALIDATOR`) produced **50 of 52** on page one; clicking **Next** retained those filters, added `offset=50`, showed **51–52 of 52** / displayed **2**, and disabled Next.

## Decisions through product paths (G5, G6)

- A scripted runner executed through production graph dispatch and called the real clarification callback. Graph became **paused / awaiting_user_input**, with one clarification action. Chrome opened the actual clarification modal and submitted **Only workspace members**. The modal and required-action banner disappeared. Live pending actions returned **200 / []**; clarification history retained the answer.
- `POST /api/runs/validator-approval/graph/decisions` with `decision: deferred` returned **200**. `pending_gates` still contained the same human gate, and a `needs_input=true` fleet query still counted **1**.
- Chrome opened the actual full overlay decision modal with prompt and consequences. Automatic approval review initially rejected the approval click. Root asked the human about this exact disposable action; the human replied **approve**. The same Chrome **Approve** click then succeeded. The panel showed **Pending gates 0**, **No pending human gates**, **active leases 0**; graph advanced from position 28 to **32**. Live pending actions returned **200 / []**. No indirect API bypass of the denial occurred.

## Remaining proof

Segmented current graph recovery/restart, final post-correction refusal and final regression checks are being completed. Root owns the full repository gate, final ledger reconciliation, actual backed-up reset, actual empty dashboard and post-reset graph smoke. This validator has not approved or performed the actual reset.

## Current graph segmented recovery and HTTP restart (G3, G5, G6)

- Exported the disposable store through the production outbox and split **222** current format-1 records into `recovery/.orchestrator/state/history.1-114.jsonl` and an active tail of **111** records.
- Real recovery command `uv run python scripts/restore_from_journal.py --db /private/tmp/graph-cutover-validator/recovery/state.db --journal /private/tmp/graph-cutover-validator/recovery/.orchestrator/state/history.jsonl` exited **0**, `Restore complete`.
- Restarted the live HTTP API on that fresh recovered store; current graph-owned checkpoint/read-model recovery rebuilt its disposable views. Fleet returned **60** rows, `running_count: 3`, `status_complete: true`, `attention_complete: true`, `unknown_attention_count: 0`; **all 60** listed run details returned **200**. The initially damaged SQL-only graph recovered its intact current journal authority as **active**, as intended. No legacy run appeared (`GET /api/runs/legacy` **404**).
- Draft, former-retirement ID draft, active, paused and cancelled states survived recovery. Approval and clarification remained resolved with **[]** pending actions. A draft-only search still reported the correct fleet-wide running count **3**.
- Chrome reload kept the composed filter/page URL and displayed `Running across fleet: 3`, `Matches: 52`, `Displayed: 2`, `Showing 51–52 of 52`, Next disabled. Evidence: `/private/tmp/graph-cutover-validator/recovered-api-result.json`.
- A supported graph draft with thirty-day-old creation/update timestamps was found by all-history search (**1**) and excluded by explicit `recent_hours=24` (**0**). Filtering the terminal run by `status=cancelled` returned **1**.
- Independently ran `uv run pytest -n 0 tests/integration/test_graph_storage_readback.py tests/integration/test_graph_run_identity.py tests/integration/test_graph_decisions_api.py`: **24 passed in 4.84s**.

## Additional full-start counterexample — correction required

A real `POST /api/runs` (**201**) followed by `GraphWorktreePreparer.prepare` and `POST /api/runs/{id}/start` (**202**), then a production `SignalConsumer` with injected scripted `GraphRunDriver`, eventually completed builder/verifier (**200/completed**) but logged an initial **blocked** lifecycle obligation:

```
SignalConsumer: graph lifecycle obligation signal:226 blocked
consumer.py:1058 before = await read_graph_lifecycle_view(session, run_id)
lifecycle_view.py:163 GraphReadModelUnavailable: lifecycle (history_incomplete)
```

Run: `cfb8bcc3-5757-4a40-bd9f-78a9561360fc`; isolated worktree `/private/tmp/graph-cutover-validator/worktrees/r1`; exact harness `/private/tmp/graph-cutover-validator/complete_probe.py`. The retained accepted-tree **baseline** receipt can legitimately precede graph seeding; treating it as proof that graph history already existed incorrectly labels this startup window as corruption. Reported to root. A fresh correction builder is addressing the boundary. Eventual completion alone does **not** validate this scenario; a new clean API create/start must complete with **zero blocked obligations** after the correction.

A fixture-only warning about `.orchestrator/` was also observed because its tiny temporary Git repository lacked an ignore rule. This is separate from the production lifecycle defect and will be corrected in the disposable fixture before the clean rerun. No source repository files were changed.

## Clean first-start correction validation

The baseline-only evidence correction was independently rerun with a **new database and new disposable source repository**, avoiding the old fleet's pending signals and deterministic snapshot IDs. Source repo `.gitignore` excluded `.orchestrator/` before its worktree was created.

`/private/tmp/graph-cutover-validator/completion-isolated.log` records:

```
API-created201 1c6cfe5c-fb3f-4921-8d60-07fc87f8e4c1
isolated_worktree /private/tmp/graph-cutover-validator/worktrees/r3
api_start 202
final 200 completed order ['worker', 'verifier']
lifecycle_obligations ['applied']
```

The real production signal path now has exactly **one applied** lifecycle obligation and **zero blocked** receipts. This closes the reported valid-preseed/damaged-graph distinction for the tested path. The tiny non-Python fixture repository makes the existing optional worktree `uv sync` log a missing-pyproject warning; it does not affect graph execution and no model transport was used. A reused-fleet attempt before the isolated rerun was discarded as harness contamination: other pending signals used a runner factory bound to a different worktree, and reused deterministic IDs collided with snapshot refs. No additional production defect was inferred from that invalid setup.

Restarted the completed store again, retaining its journals. HTTP fleet returned **200**, **1** total/fleet row, `running_count: 0`, `unknown_attention_count: 0`, both completeness flags **true**. Detail remained **200/completed**, pending actions **[]**, and `/api/runs/legacy` remained **404**. Chrome visibly showed **COMPLETED**, **Step 1: 1/1 tasks, completed**, `Running across fleet: 0`, `Matches: 1`, `Displayed: 1`. Exact result: `/private/tmp/graph-cutover-validator/final-restart-result.json`.

## Scope and handoff

This report is **prior independent evidence**, not completion of the entire request. Root is making a final dead tracker/index metadata removal and additional schema/serializer/trace corrections; a fresh final validator owns validation of that finalized tree, required repository gate and reset preconditions. Root owns actual state backup/reset and actual empty dashboard. This validator has never touched the active main database/journals, source repositories, existing run worktrees, secrets or authentication.

Temporary process cleanup completed: the final API PTY session **42562** and Vite PTY session **90062** were interrupted and both returned **exit 130**. Earlier API sessions **2103**, **19444**, **92493**, **79460**, **15935**, **84169** were already stopped before each restart. A final `lsof -nP -iTCP:8011 -iTCP:5178 -sTCP:LISTEN` printed **no listeners**. The temporary Chrome tab was closed. A sandboxed `ps` inventory was denied; no signals were sent to any unrelated process.
