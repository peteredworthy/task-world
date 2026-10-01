# Fresh Astra Medium final gap review — v13

**Verdict: NOT CLEAN. G29 reopens R04: current verification blockers, grades and outcomes lack candidate/report ownership.** G28's execution-exhaustion correction passes its independently rerun counterexamples, but another augmented builder/verifier round is required. One coherent provenance correction should cover all G29 manifestations below.

Fresh `/root/astra_final_gap_review_v13`, requested Astra Medium with no inherited conversation. Acknowledged immutable criteria-v13 SHA-256 `298b60d2550d0ae5d758a1becfa8ad8a189ea278e5556a0d4797a53e6af8d17f`. Reviewed the original full prompt, recommendations, all21 original finding summaries/evidence pointers, report scope, owner decisions,17-row ledger/scope map, architecture/testing obligations, ordinary reports and prior fresh v8/v10/v12 reviews, builder/v13 and independent verifier/v13 receipts. All21 report IDs map exactly into the17 scope rows.

`/private/tmp/astra-v13-review-binding.json` records criteria, evidence hashes and all1,172 gate10 manifest hashes. Both gate10 source maps are identical; all1,172 current files matched before and after this review. I changed no source, tests, criteria, ledger, Git, auth, live database or history. New work is confined to disposable state/scripts/evidence under `/private/tmp`. No model transport or application lifespan over copied history was started.

## G29 — verification details are selected by phase-local number and lexical row order, not current report identity (R04, P2)

Owner: `GraphRunLifecycleService.task_progress`, `src/orchestrator/graph_runtime/lifecycle_service.py:457–493`, with final grade lookup at521. Its bounded rows are ordered by node_id. It:

- adds every failed verification report's reasons when its producer-attempt equals that report's node's current local attempt, without checking whether its candidate is still current;
- overwrites `attempts[record_attempt]` and `grades_by_attempt[record_attempt]` while iterating nodes;
- selects current grades by maximum local attempt number.

The newer work-start provenance at494–519 correctly limits node-failure classification, but does not govern this report branch. `api/presenters/graph_steps.py` serializes the resulting blockers/grades/outcomes, and actual `RunBoard` displays them. This is not a missing global task counter: independent verifier nodes can legitimately share a local attempt number while reporting on different candidates.

### Independent actual API, record and rebuild counterexamples

Reproduction prefix, from the implementation worktree:

```
PYTHONPATH=. UV_CACHE_DIR=/private/tmp/task-world-architecture-uv-cache uv run --no-sync python /private/tmp/astra-v13/SCRIPT.py
```

Scripts create disposable real SQLite, use production GraphEventStore append/maintained owners, production GraphController.agent_died for the retained exhaustion control, actual ASGI GET and both explicit `rebuild_read_models` / `rebuild_archival_views` owners. New verification/candidate histories are supported retained event carriers, not claims of newly executed modern planner/model verification. Prior v10 actual leased planner evidence separately proves multiple worker/verifier pairs in one region are admitted.

1. **`historical-verification.py/.json`: stale current blockers.** Before the v13 current candidate2 matrix, insert candidate1 with a failed verifier report at local attempt1 and distinctive old reasons. GET200 reports the correct current `needs_revision`, `blocked_environment`, and `blocked_invalid_test`, but all3 `graph_blockers` contain the old candidate's reasons. The current revision case additionally has its genuine current reasons. Both owner rebuilds preserve these responses. For environment/invalid-test cases, old verification reasons are the only reported blocker detail; the UI therefore suppresses its honest “Detailed blocker evidence unavailable” message.

2. **`same-phase-history.py/.json` and `same-phase-renamed.py/.json`: lexical grade selection.** Old verifier local attempt2 evaluated candidate1; current verifier local attempt2 evaluated newer candidate2. Old report gradeF, current report gradeC. With old node `z-old-verifier`, GET returns current `needs_revision` with gradeF. Renaming only that old node to `a-old-verifier` returns gradeC. Current attempt2/max3, current region, report content and chronology stay unchanged. This isolates node-name ordering as the selector. Rebuild equality holds in both variants.

3. **`same-phase-passed-history.py/.json`: obsolete success overwrites current failure.** Old candidate1's report is passed/A; newer candidate2's report is failed/C. Actual full-node GET200 for `z-old-verifier` retains `old-report`, candidate `old-candidate`, graph position11, passed/A. Full-node GET200 for `verifier` retains `report`, candidate `candidate-needs_revision`, graph position16, failed/C. Yet actual run GET200 says `graph_state: needs_revision`, current gradeA and attempt2 outcome`passed`. Current attempt2/max3 remains correct. Explicit owner rebuild repeats the contradiction. Environment/invalid-test cases also inherit old gradeA/passed where their new candidate has no current verifier report.

These probes retain old report evidence successfully at full-node readback. The defect is presenting that evidence as the current candidate's result. The appended active variants are diagnostics: with the failed old candidate still latest, canonical needs_revision can legitimately remain; that fact is **not** treated as another gap.

### Actual downstream UI and red assertions

`render.ts/.cjs/.json` feeds the exact independently returned API responses to actual `RunBoard` via React SSR. All3 old failure strings are rendered as current blockers; environment/invalid-test unavailable-detail messages disappear. `render-passed.ts/.cjs/.json` renders the exact passed-history response: the current needs-revision card shows gradeA and **Accepted** for #2; gradeC is absent. This is real component rendering, not browser interaction.

Rebuild renderers with installed `ui/node_modules/.bin/esbuild SCRIPT.ts --bundle --platform=node --format=cjs --jsx=automatic --alias:react=<implementation-worktree>/ui/node_modules/react --outfile=SCRIPT.cjs`, then `node SCRIPT.cjs`.

`assertions.py/.log` first passes the independent existing controls, then deliberately fails10 expected-behavior assertions for obsolete blockers, current grade/outcome, node-renaming invariance and actual UI output. The log exits1 on desired behavior, not on a test asserting the defect is acceptable. No product workaround was introduced.

### Coherent correction criteria

Use retained canonical current candidate/report/execution identity to select current verification reasons, grades and outcomes. Preserve historical reports and attributable phase-local history; do not silently flatten distinct reports with the same local number by node sort order. If the bounded serving data cannot establish ownership, present explicit unavailable evidence rather than inventing a current grade/result. Add bounded maintained provenance and honest contract-version unavailability/owner recovery if needed; API readers must remain repair/replay-free.

Cover old failed and old passed reports against current revision, environment/invalid-test block, current active/pending work and accepted controls; distinct and colliding local verifier numbers; deterministic node-name permutations; current/no-current candidate/report cases; both live maintained updates and full owner rebuild. Preserve genuine current reasons/C grades, genuine current exhaustion without a candidate, G28 latest-work protections, current/report retry distinction, and intentional worker/verifier limit precedence. Current attempt2/max3 is unchanged in all new variants and the previous grade-budget control passes: **no new budget-counter defect is asserted and no global counter is requested.** Do not repair only the stale-reason line while retaining outcome/grade overwrite.

## Independent green controls and full-target reconciliation

Fresh disposable executions in `/private/tmp/astra-v13/`:

- `producer.py`: G28 actual historical exhausted agent_died followed by revision/environment/invalid-test or active work; correct disposition, no old infrastructure blocker, GET200 and repeated rebuild equality.
- `current.py`, `pending.py`, `reused.py`, `late-output.py`: current exhausted retry remains visible despite pending verifier, reused node generation and late old usage/generic output. No phase-local budget reinterpretation.
- `matrix.py`: G25/G26 actual typed death, different display wording, ordinary nonexhaustion, misleading reason with explicit nonexhaustion trigger, active/ready replacement; obsolete-cache API unavailable without repair, events unchanged, explicit owner recovery equal.
- `recovery.py`: actual baseline→request_runner_recovery→complete_runner_recovery producer retains typed exhaustion despite distinct display text, through API/rebuild.
- `grade-budget.py`, `revision-ready.py`: existing mixed worker/verifier grade/budget and ready-revision controls pass. Those cases do not contain two different candidate reports at the same local verifier number.
- `route-isolation.py`: eight actual GETs through two real cached apps and real injected barriers, both request orderings and exchanged ownership; all pass.
- Focused foreground regression command in `regression.log` passed14, deselected67 in7.57s: `uv run --no-sync pytest --run-slow -n 0 -o cache_dir=/private/tmp/astra-v13-pytest-cache tests/integration/test_graph_progress_failure_ownership.py tests/integration/test_graph_api.py -k 'execution_owns or typed_agent_death or exhausted_history or old_current_node or ready_revision'`.

Full-scope prior product receipts remain attributed to their owners, not falsely claimed regenerated here:

- R01/R02/R06: actual leased compound clarification/retry/verifier/output isolation, generated same-name navigation/answer/inspector/activity, coherent bounded detail pagination, normal completed-cache preservation/repair, unavailable and stopping transitions have API/browser/driver receipts. No new failure was reproduced there.
- R03: owner-approved exact58 mode-sensitive retirement preserves canonical audit and Git; current disposable full-DB refresh proves174 retired route404s and38 graph detail200s with117956 canonical events/96 audit rows unchanged and repeat stable. Earlier full62GB fresh restore remains separately source-bound; current refresh is not a second full restore. No new contradiction found.
- R04: G25/G26/G28 corrected scopes pass, but G29 blocks whole-row acceptance. Current graph_state and budget alone do not prove current verification evidence.
- R05: exact modal confirmation/cancel, skipped agent notice and real production-wired fresh-process shutdown continuation support the recorded policy. Fixture omissions are not converted into product proof.
- R07/R08: typed injected submission ownership, actual lock/receipt/interruption/restart evidence and fresh startup/import/qualification receipts remain; cached app ownership was independently rerun. Remaining package coupling is documented rather than claimed eliminated.
- R09/R11/R12/R13: typed real routes, terminal authority rejection/evidence-only callbacks, live detector/factory/public compatibility and strict shared limits/durable restart accounting have explicit receipts. Corrected architecture map names ToolDetector and separate factory ownership. No additional defect reproduced.
- R10: deterministic CLI/Codex/OpenHands adapter-to-durable acceptance, protected receipt replay, exact scoped MCP URL and owned process proof remain valid within their recorded scope. Later OpenHands/root receipt probes supplement older ordinary reports. Docker container execution/scope remains explicitly unproven under the original unavailable-environment permission. No paid reliability or arbitrary detached-descendant containment claim.
- A01/A02: representative transitive query traces and distinct terminal-consumer semantics support selected existing-behavior dispositions; no exhaustive440-function or forced-unified-terminal claim. A03 has invalid-phase/checkpoint counterexamples,45 omission controls and six-phase/legacy preservation. A04 retains display-only historical marker compatibility with identified resume authority.

Gate10's6,280 default tests/4 skips,122 qualification cases (8serial+114parallel),511 UI tests/66files, Pyright0/Ruff/format761/UI static/permanent gates remain root-attributed frozen-source regression evidence. I did not rerun the full gate or62GB restore. They do not override G29's actual API/UI contradiction.

## Required next round

Record G29 under R04, issue one shared revised full criteria file to fresh builder/verifier roles, correct current verification provenance coherently, independently prove all manifestations and retained controls, run required gates and obtain another fresh Astra Medium full-target review. This review does not authorize completion. No additional new gap is asserted.

Retain `/private/tmp/astra-final-review-v13.md`, `/private/tmp/astra-v13-review-binding.json`, and `/private/tmp/astra-v13/` scripts, JSON, renderers, assertion/regression logs. Parent root owns durable copying and ledger changes.
