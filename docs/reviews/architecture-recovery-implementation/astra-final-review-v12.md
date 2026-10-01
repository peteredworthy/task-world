# Fresh Astra final gap review — criteria v12

**Verdict: not clean. G28/R04 requires another augmented builder/verifier round.** The fixes for typed exhaustion, active/ready/accepted replacements and cached-route dependency ownership pass their independently rerun controls. Historical exhaustion still conceals a newer canonical revision, environment blockage or invalid-test blockage. Gate9 does not close this interaction.

Fresh role `/root/astra_final_gap_review_v12`, Astra Medium, received explicit file context without inherited conversation. I acknowledge criteria SHA-256 `ee842c94014fc4e30e153a7acc1843d76da42841746829425b47d5a78e8f21ac`. The full implementation prompt, recommendations, all21 original finding summaries and report inventory, recorded decisions, repository instructions, architecture/proof methodology,17-row ledger/scope map, ordinary evidence, v8/v10 final reviews and v12 corrections formed the review scope. No criterion was relaxed. Mechanical inventory confirms all21 original IDs map exactly once into17 requirements.

`/private/tmp/astra-v12-review-binding.json` verifies gate9 before/after maps are identical and all1,171 current files match them, including the owner/UI sources exercised here. All new scripts/reports/evidence are under `/private/tmp`. No source/test/ledger/criteria/Git/auth/production-history changes, live runner action or paid model call occurred. The root owns the full gate; this review did not repeat it or the62GB corpus.

## G28 — historical exhaustion hides current revision and blockage (R04, P2)

The owner is `GraphRunLifecycleService.task_progress`, `src/orchestrator/graph_runtime/lifecycle_service.py:405–411,491–499`. It treats accepted/in_progress regions and certain runnable regions as superseding old node failures. When a later candidate instead has a current revision, environment or invalid-test blocker, the earlier exhausted worker still unconditionally supplies `retry_exhausted` and its obsolete reason. The UI at `ui/src/components/dashboard/RunBoard.tsx:58` prioritizes that disposition over the correctly retained canonical graph_state.

Reproduce from the implementation worktree:

```
PYTHONPATH=. UV_CACHE_DIR=/private/tmp/task-world-architecture-uv-cache uv run --no-sync python /private/tmp/astra-v12/producer-blocked.py
```

The probe uses real disposable SQLite, production GraphController/GraphEventStore, real ASGI GET requests and explicit maintenance-owner rebuilds. First it creates a matching leased worker in `step-1/task-1` at attempt1/max1, then invokes actual `agent_died(reason="historical infrastructure failure")`. The accepted durable events carry typed `max_attempts_exhausted` independently of that wording. Later supported retained carriers create worker attempt2/max3 and its new candidate. Three separate histories then have a failed verification report, environment check failure or accepted invalid-test oversight decision. An active-leased replacement is the fourth control.

The canonical projection selects the later candidate and its current state. Every GET returns200, progress available, attempt2/max3. Repeating both public owner rebuilds produces identical steps. Actual observed results:

| Current canonical state | Public disposition | Public current blockers | RunBoard render |
| --- | --- | --- | --- |
| needs_revision | retry_exhausted | Old infrastructure failure plus current revision/requirement reasons | retry exhausted; needs revision label absent |
| blocked_environment | retry_exhausted | Old infrastructure failure | retry exhausted; blocked environment label absent |
| blocked_invalid_test | retry_exhausted | Old infrastructure failure | retry exhausted; blocked invalid test label absent |
| in_progress, leased active control | null | empty | in progress; no exhaustion |

The source establishes why: the later candidate and verdict/check/oversight facts own graph_state in `graph/projections.py:6350–6394`; the separate progress reader unions an earlier worker failure back into current disposition without identifying whether that failure remains current. This is not an argument that every failed worker is irrelevant whenever a candidate exists.

`/private/tmp/astra-v12/render.ts` renders the actual RunBoard component from the exact newly returned API JSON. `render.json` retains full HTML and assertions: all three incorrect exhausted labels are present; all three actual state labels are absent; old blocker visible. This is actual component SSR, not browser-interaction proof. Build with the installed esbuild using `--bundle --platform=node --format=cjs --jsx=automatic --alias:react=/Users/peter/.codex/worktrees/architecture-recovery-4039/task-world/ui/node_modules/react`; then run the generated CJS with node.

`assertions.py`/`assertions.log` verifies the typed producer, GET200, explicit-rebuild equality, active control and existing v12 matrix controls, then intentionally fails the three expected current-disposition assertions. These are behavioral red cases, not tests asserting the defect is desirable.

### Paired control: current exhaustion must remain visible

`current-exhausted-control.py/.json` starts from the revision history, then adds an actually leased current retry at attempt3/max3 and invokes production `agent_died` for that execution after the revision. Here canonical graph_state remains needs_revision, but retry_exhausted **is appropriate** because the current retry really exhausted. Actual GET and repeated owner rebuild retain that result and the current failure reason.

Consequently, adding needs_revision/blocked states to an unconditional suppression set would fail this control. The correction needs current failure/candidate/execution provenance, with historical failures retained as history and current unresolved exhaustion retained as actionable. Preserve intentional worker/verifier phase-local attempt, grade and budget policy. Do not invent a run-global task counter or assume independent node counters define a universal chronology. This review did not test a higher historical node counter against a lower newer node counter; that is a useful additional provenance control for the next pass, not a demonstrated second gap here.

### Proof boundary and fixture limits

The exhaustion event is produced by the actual command owner. Later candidate/revision/check/oversight facts are supported retained-history readback carriers, not a newly executed modern planner/recovery/model path. Prior v10 scripted planner evidence separately establishes multiple worker/verifier pairs in one region are admitted; it does not establish this exact new exhaustion sequence through a modern runner. These proof scopes must remain distinct.

The first producer variant read directly after manual historical appends: two cases correctly reported unavailable until explicit maintenance rebuild, so that initial equality assertion failed. The final script restores historical caches through the existing owners before first GET and repeats the rebuild to compare stable current readback. That fixture issue is not classified as a new producer/cache defect. The first render invocation consequently saw empty JSON; final rendering follows the successful producer run. No product code changed to accommodate either fixture issue.

## Independently rerun controls and full-scope reconciliation

New executions copied and inspected the ordinary verifier's disposable scripts, then ran against fresh state: `matrix.py`, `route-isolation.py`, `grade-budget.py`, `revision-ready.py`, `recovery.py`. Their outputs are under `/private/tmp/astra-v12`. Matrix assertions independently confirm G26 arbitrary wording, ordinary nonexhaustion, misleading reason with explicit nonexhaustion trigger, G25 active/ready replacement behavior, stale contract read-only unavailability and owner recovery. The recovery command script passes its second producer checks. Grade/budget and ready-revision scripts pass existing mixed worker/verifier current-grade provenance and revision controls. The route-cache script passes both app orderings and exchanged enabled barrier ownership with real separate apps/DBs, cache explicitly enabled. These checks validate their exact cases; they do not supersede G28.

Full-target evidence was assessed as follows; older receipts remain attributed to their producers rather than claimed freshly regenerated here:

- R01/R02/R06: genuine leased compound clarification/prompt/output ownership, historical identity distinction, generated same-name navigation/answer/inspector/activity isolation, coherent anchored pagination, normal completed cache preservation/repair, unavailable and stopping transitions have concrete prior API/browser/driver receipts. G23 and G21 proof scopes remain explicit. No new failure was reproduced in these boundaries.
- R03: exact58 immutable mode-sensitive retirement remains owner approved. Current root refresh proves174 retired route404s,38 graph detail200s,117956 canonical events/96 audit rows unchanged and repeated bootstrap stable. The earlier full62GB fresh restore is separately source-bound; current full-DB refresh and96-carrier fresh bootstrap are not another full restore. Git preservation and unrelated legacy/graph-ID collision controls are retained. No new retirement contradiction found.
- R04: latest source and v12 fresh controls fix G25/G26 for their selected cases, but G28 reopens whole-row acceptance. Current and historical failure identity require another correction; passing gate9 and ordinary row status cannot close it.
- R05: retained exact confirmation/cancel requests, skipped prompt notices and process-wired fresh shutdown continuation support the specified pause/resume policy. Unsupported omitted-registry setup remains a fixture limitation, not product proof.
- R07/R08: typed injected submission ownership, lock drainage/receipt/restart evidence, fresh imports/startup/qualification and now independently rerun cached-app collaborator isolation support their claimed boundaries. Remaining package coupling is documented; no full public-API redesign claim follows.
- R09/R11/R12/R13: retained real typed-cause routes, completed authority rejection plus evidence callbacks, live detector/factory/public prompt compatibility, shared strict limits and durable restart accounting have explicit receipts. The corrected architecture map names ToolDetector and RunnerFactory correctly. No new defect reproduced in these scopes.
- R10: CLI/Codex/OpenHands deterministic adapter-to-durable acceptance, scoped URL and registered/owned process proof remains narrower than model reliability. The later OpenHands adapter receipt and root protected-rejection replay close the previously explicit gaps in older ordinary reports. Docker container lifecycle/scope remains unproven under the original unavailable-environment permission. No paid transport or arbitrary detached-descendant containment is claimed.
- A01/A02: representative transitive projection-query tracing and distinct terminal-consumer semantics justify the selected existing-behavior dispositions; not exhaustive440-function proof or a forced generic terminal policy. A03 records the actual invalid-phase/checkpoint counterexample, six-phase/legacy preservation and45 omission controls. A04 retains display-only reopen-marker compatibility with identified resume authority. No speculative persisted-model rewrite or unsupported historical cutoff is justified.

Root gate9 reports6,273 default tests,4 skips,115 qualification cases and511 UI tests, plus Pyright/Ruff/format/permanent checks. The matching1,171-file manifests make these useful final-source regression evidence. They are not substitutes for the new actual API/UI counterexample.

## Required next round

Record G28 under R04; issue identical revised full criteria to fresh builder/verifier roles. Establish current-versus-superseded failure ownership mechanically, retain the genuinely current exhausted-retry control, verify actual API/RunBoard/read-model rebuild plus relevant generated/declared provenance interactions, run required gates and obtain another fresh Astra Medium full-scope review. This review blocks whole-task acceptance.

Retain `/private/tmp/astra-final-review-v12.md`, `/private/tmp/astra-v12-review-binding.json` and `/private/tmp/astra-v12/` scripts/JSON/logs. No other new in-scope gap is asserted.
