# Fresh Astra final gap review — criteria v8

Verdict: **not clean; another augmented builder/verifier round is required.** Two independently reproduced product gaps remain in generated task readback and one documentation correction remains in the original unused-detector scope. Do not claim whole-task acceptance on gate6.

This is the fresh `/root/astra_final_gap_review_v8` review requested with `gpt-6-astra`, medium reasoning, no inherited context. Criteria v8 SHA-256 is `32008d2cd415663f0aedf7932afcc23fd50fc1f2b4e667183a3642b58a9cddb4`. The authoritative implementation prompt, recommendations, all21 finding inventory/evidence pointers, decisions, requirements/scope map, discovered G01–G21, ordinary reports, repository instructions, architecture and testing methodology formed the review target. Existing product receipts and source inspection support the review; new probes below independently exercise the actual API and UI component boundaries. No paid model call, production database/journal manipulation, source/test edit, commit or merge occurred.

`astra-v8-review-binding.json` verifies both gate6 manifests are identical and **all1,166 current tracked manifest files still match**. Existing gate counts (6,271 default Python,106 qualification,506 UI) are root-attributed regression evidence, not a substitute for these counterexamples. This review did not rerun the entire gate or the62GB corpus.

## G22 — generated task retry limits and exhausted status are still inaccurate (R04)

Priority2. `api/presenters/graph_steps.py:171,192` retains a second dynamic-task construction path. It hard-codes `max_attempts=1` and calls `_task_status` without the `retry_exhausted` override present for declared tasks. `GraphTaskProgressValue`/`GraphRunLifecycleService.task_progress` also discard the canonical max-attempt field already retained in node detail.

Independent procedure from the implementation worktree:

```
PYTHONPATH=. UV_CACHE_DIR=/private/tmp/task-world-architecture-uv-cache uv run --no-sync python /private/tmp/astra-v8-dynamic-progress-probe.py
```

The script creates fresh disposable SQLite, uses production `GraphEventStore` maintained owners and archival rebuilds, and sends real ASGI GET requests. It constructs supported canonical historical node carriers for `step-1/generated-task`, absent from the embedded routine's declared tasks. This is historical readback proof, not modern planner-admission or model reliability proof.

Expected: canonical attempt2/max3 is presented as2of3; canonical failed attempt3 with `max_attempts_exhausted` is reported failed/retry exhausted with max3. Observed:

| Case | Actual GET run | Actual full node GET |
| --- | --- | --- |
| Active | 200; current_attempt2, max_attempts1, graph_progress_available true | 200; prompt_summary.task_progress attempt2/max3 |
| Exhausted | 200; status pending, current_attempt3, max_attempts1, graph_disposition retry_exhausted; node state failed | 200; attempt3/max3 and max_attempts_exhausted reason |

`RunBoard` then mechanically renders **Attempt2of1** from that exact real response. The actual React component was rendered with `react-dom/server`, not a stubbed successful API value. `astra-v8-render-result.json` records `wrongAttemptLabel=true` and full markup. This is a component render, not a live browser interaction claim.

Fix acceptance: derive the applicable limit from the canonical owner, retaining unknown/unbounded semantics rather than inventing1; share the exhausted-status mapping across declared and generated tasks. Independently prove generated active/revision/exhausted behavior through actual run API and UI, including a production-generated region and replay. Preserve static-task semantics and current-attempt grade provenance.

## G23 — planner grouping hides compound generated clarification ownership (R01/R02 interaction)

Priority2. Dynamic regions with an owner step absent from the routine are appended to the first planner display group (`graph_steps.py:145–149`), but that group's pending count was computed earlier against the planner ID. The count is never recomputed from the appended owners. `StepTimeline.tsx:28` trusts explicit0 and cannot fall back to the tasks' pending actions.

Independent procedure:

```
PYTHONPATH=. UV_CACHE_DIR=/private/tmp/task-world-architecture-uv-cache uv run --no-sync python /private/tmp/astra-v8-dynamic-pending-probe.py
```

The fresh disposable graph has a planner routine plus two current leased node carriers owned by `generated-a/T-01` and `generated-b/T-01`. The real production clarification writer accepts both exact node/execution/step/task requests. Actual GET pending-actions returns200 with both owners; actual GET run returns200 with pending_action_count2. Both displayed tasks retain the correct distinct step_id and pending_action_type clarification, but their enclosing planner StepSummary has pending_action_count0. The task pending_clarification_count fields are null.

Actual `StepTimeline` rendered from that exact API response has no pending-action badge (`astra-v8-render-result.json: pendingBadgeMissing=true`). This does not rely on a mocked response. Scope is legitimate leased direct writer over retained carriers, not full planner dispatch.

Two related consumers need correction/validation in the same pass: `RunCard.tsx:467` constructs the pending deep link with the containing display step ID (`plan`) rather than `task.step_id`; `RunBoard.tsx:169` uses bare task.id as sibling key when both generated T-01 values share the planner group. These two are source-supported interaction risks; this review did not execute a badge click or reconciliation update, so no independent end-to-end click-failure claim is made. Preserve actual task identity separately from presentation grouping.

Fix acceptance: recompute displayed-group pending counts from contained compound owners, retain explicit task counts, use actual compound owners in navigation and React keys, and verify a pair of same-name generated tasks through real serialized answer URLs, actual UI badges/clicks, inspector/task activity isolation and replay. Do not repair this by enforcing run-global task-ID uniqueness.

## R12 documentation correction

The architecture directory map still describes `agent_detector.py` as “Registry-based runner detection (preferred over detector.py)” at line300 and lists deleted `detection/detector.py` as the live GET owner at line312. This contradicts actual explicit `ToolDetector` detection, separate live factory registration, and the document's later TD-02 paragraph. It repeats the original plausible-but-unused extension-path guidance. Update these exact map entries in the same corrective pass. No functional failure is inferred from documentation alone.

## Remaining scope and honest limits

All21 original findings remain mapped to R01–R13/A01–A04; G01–G21 remain represented by the ledger and ordinary receipts. Existing evidence was assessed as component evidence, not independently regenerated wholesale in this review:

- R01/R02/R04/R06: leased duplicate declared-task contexts, output ownership, coherent pagination, unavailable/stopping UI, normal completed cache preservation and original-history repair have concrete API/UI/driver receipts. They do not cover the generated-task branch above. Reopen R01/R04 and relevant R02 interaction acceptance.
- R03: owner-approved exact58 mode-sensitive retirement is explicit. The copied117956-event/96-row database and174 retired-route requests,38 retained graph reads, audit equality, repeated populated bootstrap, new legacy/mode collision/liveness/stats/Git controls support the current operational policy. The fresh96-carrier subset is correctly not described as a second full62GB restore. Prior whole-corpus restoration remains separately source-bound. No new R03 contradiction was found in this review.
- R05: source and independent receipts retain explicit skip confirmation, skipped-prompt notice and supported process-wired fresh shutdown recovery. The previously omitted-registry fixture is correctly excluded from supported behavior claims.
- R07/R08/R09/R11/R13: typed collaborators, fresh import/startup/qualification probes, typed HTTP causes, completed-decision safeguard with evidence callbacks and strict durable budget proofs have named component receipts. No additional reproduced failure is asserted here. This is not certification of every possible consumer.
- R10: Docker image/container execution and container scope remain **unproven**. The specification explicitly permits unavailable environments to remain marked unproven; this need not invent a paid/image-pull requirement or broaden detached-process ownership. It prevents an all-runner proof claim. CLI/Codex/OpenHands deterministic adapter/receipt/process evidence is narrower than installed model reliability. The later OpenHands adapter receipt supplements the earlier verifier's explicitly missing complete adapter-acceptance proof.
- A01/A02: representative transitive query maps and distinct terminal meanings justify avoiding speculative wholesale redesign; no exhaustive440-function narrowing proof is claimed. A03 has actual checkpoint-phase counterexamples and preserved six-phase/legacy evidence; A04 retains display-only historical marker compatibility with identified resume authority. These dispositions are not converted into broad proof by the test counts.

The ledger/report still contain stale wording that says R03 policy or final Astra availability is pending in several otherwise-validated rows. Reconcile this while recording these new gaps so the current state is unambiguous. Historical reports may retain their original scope when clearly dated.

## Evidence and next round

New artifacts (currently under `/private/tmp`, to be retained under the implementation review directory): `astra-v8-dynamic-progress-probe.py`, `astra-v8-dynamic-progress-result.json`, `astra-v8-dynamic-pending-probe.py`, `astra-v8-dynamic-pending-result.json`, `astra-v8-render-probe.ts`, `astra-v8-render-result.json`, `astra-v8-counterexample-assertions.log`, `astra-v8-review-binding.json`.

The assertion log intentionally exits1 on the four observed expectation mismatches; this is retained red evidence, not a newly failing existing suite. The actual source remains unchanged. The root should issue shared revised criteria, have fresh builder/verifier close generated-task progress and compound presentation ownership together, update the R12 map, run the required gates, and then obtain another fresh Astra Medium final review. This review does not grant whole-task acceptance and does not claim absence of additional gaps after those changes.
