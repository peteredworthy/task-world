# Fresh Astra final gap review — criteria v10

**Verdict: not clean. Two R04 gaps require another augmented builder/verifier round.** The original generated-budget and compound-identity corrections pass their retained counterexamples, but task progress still conflates historical node exhaustion with current region disposition and misses the real exhaustion producer's typed classification. Do not claim whole-task acceptance on gate8.

This is the fresh `/root/astra_final_gap_review_v10` Astra Medium review, with no inherited conversation context. Exact criteria SHA-256: `13a9c0710cd68f3da51378b6b062edb18ce85ee3f29e221229517f44a4410736`. The full implementation prompt and mapped R01–R13/A01–A04 target remain authoritative. I assessed the ledger, all21 original finding inventory, G01–G24, earlier final review, ordinary evidence/dispositions, corrective source, and current independent v10 receipts. Source and retained receipts support the broad review; the new mechanical work below targets concrete interacting public readback failures, not test counts.

`astra-v10-review-binding.json` verifies both final gate8 manifests are identical and all1,171 current manifest files match. Scope mapping contains17 requirements and21 unique original finding IDs. No production source/tests/criteria/ledger, production database/history, Git, auth or paid model was modified. All new scripts/evidence are under `/private/tmp`; commands ran from the implementation worktree with `PYTHONPATH=. UV_CACHE_DIR=/private/tmp/task-world-architecture-uv-cache uv run --no-sync python SCRIPT`.

## G25 — historical node exhaustion overrides authoritative active and accepted region state (R04, P2)

At `graph_runtime/lifecycle_service.py:460–465`, every failed worker/verifier row whose retained reason is `max_attempts_exhausted` sets the region disposition to `retry_exhausted`. This decision is not scoped to the current work or authoritative task-region state. `api/presenters/graph_steps.py:42–44` then unconditionally lets that disposition override canonical `in_progress` or `accepted`. The UI prefers disposition over graph_state and colors the task failed.

The isolated counterexample in `astra-v10-active4-history3.py` records an exhausted worker at attempt3/max3, then a distinct running worker at attempt4/max5 with an active lease, both in `step-1/generated-task`. Production GraphEventStore owners and real ASGI GET return:

- canonical `graph_state: in_progress`;
- correct current attempt4/max5;
- incorrect `status: failed`, `graph_disposition: retry_exhausted`, and historical exhaustion in current blockers.

The historical carrier is explicitly a supported retained-history readback probe, not a claim of modern recovery dispatch. It precedes the active carrier, so this does not rely on comparing phase-local counters or on a lower active counter. The real API response is saved verbatim in `astra-v10-active4-history3.json`.

Separately, `astra-v10-shared-region-planner.py` uses a real leased GraphRunDriver scripted planner and actual graph_patch_callback to create two worker/verifier pairs in `shared/T-01`. The patch is accepted; actual worker dispatch and public GET occur; explicit owner rebuild preserves readback. This establishes that multiple execution nodes in one task region are supported, rather than an invented run-global node/task uniqueness violation. The probe does not induce exhaustion through that runner. Its later semantic-verifier completion is limited by the reused scripted fixture and is not claimed successful or classified as a new product defect.

`astra-v10-accepted-history.py` supplies a second retained-history check: the existing actual GraphController worker/verifier accepted baseline first returns graph_state accepted/status completed. Adding a retained failed exhaustion carrier for that same region makes actual GET report graph_state accepted/status failed/disposition retry_exhausted. Both maintained and archival owner rebuild preserve the contradiction. This appended carrier is an independent historical readback input, not a claim that a modern planner adds nodes after acceptance. The active4/history3 case is sufficient without relying on this supplemental chronology.

`astra-v10-current-render.ts` feeds these exact actual API responses into the actual RunBoard React component. Its SSR output renders “retry exhausted” for both active and accepted cases, hides “in progress”, and still shows “Attempt 4 of 5” for the active case. This is actual component rendering, not a browser interaction claim. `astra-v10-counterexample-assertions.log` records the failing expected-behavior assertions.

Acceptance for correction: canonical region/current execution facts must own current disposition, blockers and status. Preserve old failure/outcome evidence as history without overriding accepted or active work. Exercise active replacement, accepted/superseded work, and pending-but-runnable replacement controls through actual API and UI. Inspect current-attempt/grade/budget provenance in the same owner path, but do not invent a global task-attempt counter or change intentional worker/verifier precedence. Keep readers bounded and repair-free. No wholesale projection redesign is requested.

## G26 — actual agent_died exhaustion is rendered pending (R04, P2)

This is a real owning-producer counterexample, independent of G25's historical classification case.

`astra-v10-real-exhaustion.py` prepares a leased retained worker at attempt3/max3 and invokes the production GraphController `agent_died` command with matching lease/execution and the ordinary reason `process_exit`. The durable command accepts it and produces:

- `FailureRecord.error_class: max_attempts_exhausted`, retryable false, attempt3/max3;
- `node_state_changed.new_state: failed`;
- `node_state_changed.trigger: max_attempts_exhausted`;
- `node_state_changed.reason: process_exit`.

The real GET run returns200 but presents this task as graph_state pending/status pending/disposition null. It retains process_exit as a blocker but loses the action-relevant retry exhaustion. Full node GET200 contains the failure record. Explicit maintained/archival rebuild gives the same incorrect run summary. Verbatim durable events and all responses are in `astra-v10-real-exhaustion.json`.

The producer at `graph/commands/records.py:430–454` deliberately separates typed exhaustion classification/trigger from human-readable reason. `graph_runtime/maintained_writers.py:452–455` retains only reason in task_progress, and `lifecycle_service.py:464` tests reason equality. Thus the recent seeded cases with reason exactly `max_attempts_exhausted` do not prove the ordinary real producer contract. The actual RunBoard SSR renders pending and omits retry exhausted for this exact API response (`astra-v10-current-render.json`).

Acceptance for correction: retain and consume canonical typed exhaustion cause/current disposition independently of display wording, from both applicable runtime exhaustion producers and supported historical carriers. Use actual GraphController command production through durable storage, replay/rebuild, public readback and UI. Change the reason wording in a paired control and require identical exhaustion semantics. Preserve non-exhausted infrastructure failures and G25 active/accepted replacement behavior. A test injecting only the target reason string is insufficient.

## Scope reconciliation and honest limits

The retained v10 API/browser evidence establishes the known G22/G23 corrective work: generated max limits, per-owner pending counts, actual badge click and two compound POST200 answers, exact inspector switching, seven activity-isolation assertions, stable DOM reconciliation and replay. My fresh actual API reruns confirm the original v8 active/exhausted and generated compound pending counterexamples now behave correctly. The fresh grade/budget probe also passes mixed worker/verifier current-grade provenance; this does not cover G25/G26.

Consumer inspection found TaskRangeSelectorBar's apparent bare `key={task.id}` operates on an already-compound TimelineTask ID. Legacy-only RecoveryPanel and unused flat activity grouping are not evidence of a reachable modern identity failure. The corrected ToolDetector/RunnerFactory directory map addresses G24. No new G23 identity gap was reproduced.

Other full-scope receipts remain attributed to their ordinary verifiers/root rather than regenerated wholesale here: R01 leased compound prompt/answer/output isolation; R02 supported full node detail/coherent pagination and normal completed-cache recovery; R03 exact58 owner-approved retirement preserving117956 canonical events/96 rows and38 graph reads; R05 explicit skip confirmation and fresh process-wired shutdown recovery; R06 unavailable/stopping transitions; R07 typed submission owners and durable interruption/receipt handling; R08 fresh imports/startup/qualification; R09 typed HTTP status causes; R11 completed authority safeguard/evidence callbacks; R12 live detection/public compatibility; R13 strict shared bounds and durable restart accounting. A01/A02 preserve the justified representative query/terminal distinctions; A03 phase checkpoint checks and A04 display-only historical marker retention have explicit evidence/dispositions. I found no additional mechanically demonstrated gap in those reviewed boundaries, but this is not a clean whole-target certification while R04 remains open.

R10 Docker image/container execution, container scope and full lifecycle remain explicitly unproven as permitted by the specification's unavailable-environment rule. Deterministic CLI/Codex/OpenHands receipts do not establish paid model reliability or arbitrary detached descendant containment. The full62GB fresh restore is prior source-bound evidence; current copied full-DB retirement checks and fresh96-carrier bootstrap are correctly not called a second full corpus restoration. Gate8 (6,271 default Python,107 qualification,511 UI plus static checks) remains root-attributed regression evidence only; I did not rerun that full gate.

## Required next round

Record G25/G26 under R04 and issue shared revised criteria to fresh builder/verifier roles. Correct the bounded progress owner, repeat the real producer and interacting history/current-work API/UI proofs, run affected and required gates, then obtain another fresh Astra Medium final review. This review intentionally blocks whole-task completion.

Retain these principal artifacts verbatim: `astra-final-review-v10.md`, `astra-v10-review-binding.json`, `astra-v10-active4-history3.py/.json`, `astra-v10-accepted-history.py/.json`, `astra-v10-real-exhaustion.py/.json`, `astra-v10-current-render.ts/.json`, `astra-v10-counterexample-assertions.log`, and `astra-v10-shared-region-planner.py/.log`. Supporting original-counterexample and ordinary generated-planner reruns are in `astra-v10-dynamic-progress-probe.py`, `astra-v10-dynamic-progress.json`, `astra-v10-dynamic-pending-probe.py`, `astra-v10-dynamic-pending.json`, `astra-v10-grade-budget.py/.json`, `astra-v10-planner.py/.log`. The first accepted-history script invocation omitted embedded routine metadata and yielded no steps; the fixture was corrected before recording the successful supplemental counterexample. No source change was made in response.
