# Recommended changes

30 September 2026

These recommendations use the fresh repository review and its probes. All 49 source files cited by the review still match the scanned versions. The findings below distinguish demonstrated failures from maintenance risks and behavior that has not yet been reproduced.

**Severity:** High means broken supported behavior or a serious recovery hazard under the stated conditions. Medium means misleading behavior, an incomplete agreed feature, or a material obstacle to safe changes. Low means cleanup or an additional safeguard where existing protections currently hold.

**Effort:** Rough engineer-days for one developer familiar with the repository, including focused tests and verification through the affected interface. These are planning estimates, not measured delivery times. They exclude waiting for product decisions and any additional defects uncovered during the work. Related estimates overlap; do not add them into a project total.

## 1. Give clarifications a complete task identity

**Severity: High. Effort: 2–4 days.**

**Why:** Two steps may each contain a task called `T-01`. The compiler treats them as separate tasks, but clarification lookup uses only `T-01`. A probe through the real clarification writer accepted the first question and rejected the second as a conflict. Valid routine structure can therefore prevent an agent from asking its question.

**Change:** Use step and task identity consistently for pending questions, answer carry-forward, badges, and navigation. Keep execution identity where retries must be distinguished. This recommendation assumes tasks in separate steps should be independent, as the compiler currently permits. If task IDs must instead be unique across the run, enforce that at routine validation.

[Reproduced collision](/Users/peter/code/task-world/docs/reviews/architecture-recovery-2026-09-29/analysis/identity-probe.json) · [Clarification writer](/Users/peter/code/task-world/src/orchestrator/graph_runtime/clarifications.py:117)

## 2. Repair task-detail screens that call removed endpoints

**Severity: High. Effort: 3–6 days for the retained detail views.**

**Why:** Task details and inspector views still request the former task and prompt endpoints. Requests through the real application router returned 404 for both. These views retain a dependency on an API that no longer exists.

**Change:** Connect the retained views to the graph APIs. Map the displayed prompts, files, and history to their current sources, and remove the obsolete requests. Verify by opening task details through the UI. The estimate covers this repair; a broader redesign would be separate work.

[404 probe](/Users/peter/code/task-world/docs/reviews/architecture-recovery-2026-09-29/analysis/route-probe.json) · [Retained requests](/Users/peter/code/task-world/ui/src/api/client.ts:480)

## 3. Make journal restoration respect retired and deleted runs

**Severity: High when rebuilding an empty database. Effort: 2–4 days after the restore policy is settled.**

**Why:** Empty-database startup imports archived and active journals. The import path does not apply the retirement policy used when legacy run records were removed. Retained events can therefore bring removed state back into recovery. Ordinary restarts with an already populated event database do not take this path. A full archive restore has not yet been tested.

**Change:** First restore a copy of the journals into a disposable database and inspect what returns. Then make restoration preserve historical evidence while respecting recorded deletion and retirement decisions. Agree how older removals should be recognized, because the current deletion ledger alone is not a durable restoration rule.

[Bootstrap path](/Users/peter/code/task-world/src/orchestrator/db/bootstrap.py:136) · [Deletion evidence](/Users/peter/code/task-world/docs/reviews/architecture-recovery-2026-09-27/removal-ledger.md:1752)

## 4. Show actual graph progress, retries, and blocking reasons

**Severity: Medium. Effort: 2–4 days.**

**Why:** The task summary collapses revision requests and several blocked states into “failed” and always reports attempt zero. Some UI logic still expects legacy attempt counts to decide whether a run is stuck. Users cannot reliably distinguish a requested revision, a blocked environment, and an exhausted retry from this summary.

**Change:** Drive these displays from graph state and execution evidence. Preserve the distinctions that affect the operator’s next action. Replace the old stuck-run calculation for graph runs with the graph’s lifecycle decision.

[Summary conversion](/Users/peter/code/task-world/src/orchestrator/api/presenters/graph_steps.py:10) · [Stuck-run calculation](/Users/peter/code/task-world/ui/src/lib/runStuck.ts:3)

## 5. Implement the agreed pause and resume behavior

**Severity: Medium. Effort: 3–5 days.**

**Why:** Pause reasons are free text, and the inspected API path lacks the warning and confirmation information already agreed for resume. An unanswered clarification and an unchanged blocking condition need different operator guidance from an ordinary manual pause.

**Change:** Add the agreed pause kinds: operator, awaiting input, shutdown, system fault, and blocked. Keep the detailed reason as display text. Resume should warn, require confirmation before skipping an unanswered clarification, tell the agent that it was skipped, and warn when nothing has changed for a blocked run. Preserve shutdown recovery behavior.

[Existing owner decision](/Users/peter/code/task-world/docs/reviews/architecture-recovery-2026-09-27/DECISIONS.md:247) · [Lifecycle service](/Users/peter/code/task-world/src/orchestrator/graph_runtime/lifecycle_service.py:95)

## 6. Keep progress visible during unavailable or stopping states

**Severity: Medium. Effort: 0.5–1 day.**

**Why:** The API reports when the progress summary is unavailable, but the UI ignores that flag and renders empty space. Separately, activity polling treats “stopping” as terminal, so final activity can stop refreshing before the run has finished stopping.

**Change:** Show an explicit “Progress temporarily unavailable” state and retry. Keep activity polling active while stopping, using the same terminal-state meaning as the run detail and backend.

[Empty rendering](/Users/peter/code/task-world/ui/src/components/dashboard/StepTimeline.tsx:17) · [Polling policy](/Users/peter/code/task-world/ui/src/hooks/useApi.ts:24)

## 7. Give decision submission an explicit dependency contract

**Severity: Medium. Effort: 4–8 days.**

**Why:** The decision-submission adapter accepts an untyped executor and reaches into its private locks, controller, storage, and execution state. Changing an executor detail can break submission coordination without any public interface changing. This is a refactoring risk; no current failure was reproduced from it.

**Change:** Define a typed interface or inject the specific collaborators it needs. Establish who owns locking, durable acceptance, acknowledgement retries, and cleanup before changing the adapter. Keep those responsibilities explicit throughout the extraction.

[Private dependencies](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:1661)

## 8. Reduce unnecessary eager imports, starting with qualification helpers

**Severity: Medium. Effort: 1–3 days for the first bounded change.**

**Why:** Normal runtime imports eagerly include qualification and scenario helpers. The import analysis found a five-module eager cycle and broader deferred coupling. That makes local changes sensitive to initialization order. The scan did not reproduce an import failure.

**Change:** Make the qualification helpers load only when used, while preserving their public exports and any required registration effects. Verify normal startup and qualification entry points. Use the result to decide whether further import changes are worthwhile; this estimate does not cover redesigning the entire public API.

[Eager qualification exports](/Users/peter/code/task-world/src/orchestrator/graph_runtime/__init__.py:145) · [Import measurements](/Users/peter/code/task-world/docs/reviews/architecture-recovery-2026-09-29/analysis/structure-summary.json)

## 9. Derive HTTP errors from typed causes

**Severity: Medium. Effort: 0.5–1 day.**

**Why:** One create-run error becomes a 409 or 422 depending on whether its message contains “consumed”. Editing the wording can change the API response and how callers handle it.

**Change:** Give the domain error a typed cause and map each cause to a status explicitly. Preserve the existing distinction between a conflicting reference and invalid input, with a real route test for each.

[Message-dependent status](/Users/peter/code/task-world/src/orchestrator/api/routers/runs.py:765)

## 10. Join transport tests to real acceptance and process behavior

**Severity: Medium. Effort: 3–6 days for an initial deterministic set.**

**Why:** The inspected tests separately prove configuration forwarding, runner message delivery, and graph acceptance. A transport acknowledgement alone does not establish that the graph durably accepted the same submission. Two URL-wiring tests also use mocks and do not prove that a runner can reach the configured MCP endpoint.

**Change:** Feed actual adapter payloads through the real graph acceptance path and verify the stored result or rejection. Exercise the configured MCP URL on a nondefault port from the runner context. Replace the mocked wiring tests with real injected collaborators, and use real subprocesses for process-completion claims. Cover the supported process-ownership guarantee first; detached-child failure has not been demonstrated for a supported runner.

[Transport test](/Users/peter/code/task-world/tests/integration/test_codex_dynamic_tool_receipts.py:64) · [Wiring tests](/Users/peter/code/task-world/tests/unit/test_make_graph_runner.py:13) · [Proof obligations](/Users/peter/code/task-world/docs/dynamic-graph/testing-methodology-ledger-2026-09-24.md:15)

## 11. Explicitly reject new authority decisions after completion

**Severity: Low. Effort: 0.5–1 day.**

**Why:** The local decision guard rejects failed and cancelled runs but omits completed runs, despite the recorded decision that completion is final. Other invariants rejected the attempted counterexamples, so this review did not demonstrate a reachable post-completion mutation.

**Change:** Add the explicit completed-run rejection and test it at the command boundary. Keep late callbacks that only record evidence, as already agreed.

[Decision guard](/Users/peter/code/task-world/src/orchestrator/graph/commands/callbacks.py:2124) · [Existing owner decision](/Users/peter/code/task-world/docs/reviews/architecture-recovery-2026-09-27/DECISIONS.md:278)

## 12. Remove confirmed unused alternatives

**Severity: Low. Effort: 0.5–1 day, subject to an external-consumer check.**

**Why:** The detector registry helpers and the legacy finalization example have no identified repository consumers. They leave plausible but unused ways to extend or invoke behavior, making the supported path harder to identify.

**Change:** Check whether external consumers depend on them, then remove them or isolate them with an explicit compatibility policy. Keep the live tool detector and runner-factory registration.

[Detector registry](/Users/peter/code/task-world/src/orchestrator/runners/agent_detector.py:45) · [Unused example](/Users/peter/code/task-world/src/orchestrator/graph_runtime/prompts.py:2179)

## 13. Share runner-budget limits across validation boundaries

**Severity: Low. Effort: 0.5–1 day.**

**Why:** The API and stored-configuration reader independently specify the same runner-start range, 1–16. They agree today, but changing one can make accepted requests unreadable or produce inconsistent validation later.

**Change:** Share the constraint definition and retain validation at both boundaries. Keep the existing single owner of the durable budget counter.

[API limits](/Users/peter/code/task-world/src/orchestrator/api/schemas/runs.py:33) · [Runtime limits](/Users/peter/code/task-world/src/orchestrator/graph_runtime/run_budget.py:15)

## Larger refactors to defer

I would defer a wholesale projection-interface rewrite, persisted attempt-model redesign, generic terminal-state helper, removal of historical recovery compatibility, and broader process-tree supervision. The review found structural complexity in these areas, but has not established enough about their callers, state invariants, retention requirements, or supported-runner failures to justify those changes. Each needs a concrete behavior or maintenance problem before choosing an implementation.
