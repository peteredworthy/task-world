# Acceptance criteria v5

Orchestrator-owned; full specification in ../architecture-recovery-2026-09-29/implementation-prompt.md is authoritative. Neither builder nor verifier may narrow these criteria. Owner decisions apply.

## Preserved invariants and proof policy

## Working method

Create a durable requirements ledger before implementation. Each row must contain its acceptance criteria, current evidence, status, remaining gap, regression evidence, and proof through the actual product or downstream interface. Bind validation records to the tested source revision or file digests. Store it, the scope map, pass criteria, and validation records under `docs/reviews/architecture-recovery-implementation/` in the implementation worktree. Read large JSON artifacts selectively; give fresh agents the full specification, all finding summaries, and relevant evidence pointers without filling their context with structural indexes or transcripts.

Establish the test baseline. Use fresh builder and verifier sub-agents for each pass. Attempt the full clear target, splitting only for a concrete dependency, unresolved decision, or failed validation. The verifier checks the full intended behavior, including requirements the builder says it could not finish. Follow the skill’s five-attempt retry limit and escalate specific blockers while continuing independent work.

For each issue, trace the relevant path from its producer through transport, validation, durable storage, replay, and public readback or UI. Identify the owner of each decision, identity, transition, lock, and cleanup obligation. Test interactions such as duplicate task names with retries and clarifications, resume with unanswered input, and deletion with replay. Record which boundaries apply to each requirement.

For demonstrated defects, establish a failing behavioral counterexample before fixing them. For behavior-preserving refactors, capture the valid baseline and mechanically check the intended structural improvement. Do not invent a functional failure to justify a refactor. Passing tests support only the criteria they exercise.

Preserve current user changes and follow worktree discipline. Follow all applicable `AGENTS.md` rules, including `uv run` for Python, real objects with dependency injection, public package imports, foreground tests, and required checks without bypasses. Exercise recovery in disposable Git/SQLite/filesystem state. Keep production history, journals, branches, and worktrees intact. Paid model probes and destructive live-data operations require separate authorization. Ask only for genuinely unresolved product or compatibility decisions, with a concrete explanation and options; continue unaffected work.


## R01 Clarification identity — UI-IDENTITY-03

Use complete run/step/task identity consistently for clarification ownership, lookup, answer carry-forward, UI badges, and navigation. Preserve execution identity where retries differ. Two steps containing `T-01` must independently ask and answer questions; answers must reach only the intended task’s retries and verifier. Exercise both tasks together through production acceptance and readback. Existing histories must replay consistently; surface ambiguous historical identity explicitly. Preserve the compiler’s accepted step-local task IDs unless an owner explicitly changes that policy.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R02 Task-detail API and UI — STRUCT-08

Move retained task-detail, inspector, prompt, and file views onto supported graph APIs. Define where each displayed detail comes from and handle loading, unavailable, and error states. Verify the real serialized UI requests against the backend and open the views through the UI. Normal use must not call removed endpoints or depend on restored legacy execution behavior.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R03 Restoration and retirement — LIFE-03

Restore copied active and archived journals into a fresh disposable database to establish the actual behavior. Implement a durable restoration policy that honors deletion and retirement while retaining audit evidence. Prove retained runs recover, deleted runs stay absent from operational readback, retired runs remain non-executable, repeated bootstrap is idempotent, and populated-database startup remains correct. Resolve missing historical deletion semantics explicitly with the owner before changing that policy.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R04 Accurate graph progress — UI-IDENTITY-05

Present graph-authoritative retries, revision requests, blocking reasons, attempt outcomes, and available actions. Replace legacy stuck-run heuristics for graph runs. Test representative revision, environment-blocked, invalid-test-blocked, retry-exhausted, and active states through API readback and UI. A displayed attempt zero or generic failure must not conceal the state needed for an operator’s next action.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R05 Pause and resume — LIFE-02

Implement the recorded pause kinds: `operator`, `awaiting_input`, `system_shutdown`, `system_fault`, and `blocked`, retaining detailed display reasons. Implement the agreed resume warning, confirmation before skipping unanswered clarification, notice to the agent that it was skipped, and warning when a blocked condition has not changed. Preserve shutdown auto-resume and identified lifecycle signals. Prove cancel, confirm, resume, and restart behavior through the real request and execution paths.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R06 Unavailable progress and stopping — UI-IDENTITY-01, UI-IDENTITY-04

Represent unavailable summaries explicitly, distinguish them from valid empty progress, and recover when readback becomes available. Keep activity polling active while stopping and show final events. Verify the actual UI behavior and the backend responses it consumes, including unavailable → available and stopping → terminal transitions.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R07 Decision-submission dependencies — STRUCT-02

Replace untyped executor/private-field dependence with explicit typed collaborators or an owner interface. Document and preserve lock acquisition, durable admission, acknowledgement retries, cancellation, crash recovery, and cleanup ownership. Prove acceptance, rejection, duplicate receipt handling, and interruption behavior through the submission path. Moving private access behind a new wrapper does not satisfy this requirement.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R08 Import boundaries — STRUCT-01

Remove unnecessary eager loading of qualification/scenario helpers from normal runtime imports. Preserve public exports and required registration behavior. Measure eager imports and cycles before and after; mechanically verify normal API/CLI startup and qualification entry points in fresh processes. Investigate remaining coupling relevant to safe changes without automatically redesigning the entire public API.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R09 Typed HTTP error causes — STRUCT-04

Replace exception-message substring checks with typed domain causes and explicit HTTP mapping. Preserve the intended 409/422 distinction. Exercise every affected cause through the real route and show that changing display wording does not change response semantics.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R10 Joined acceptance and runner proof — STRUCT-07, CONTRACT-03, CONTRACT-04

Replace the mocked URL-wiring tests with real injected collaborators. Prove the exact configured MCP URL is reachable on a nondefault port from each supported runner context, and that scoped tool access is enforced. Join real adapter payloads to durable graph acceptance, including authorization/identity rejection and duplicate acknowledgement cases. Verify stored evidence and replay after restart. Use real subprocesses to prove the supported process-completion and quiescence guarantees. Map coverage for all selectable runners; keep unavailable environments marked unproven. Assess detached descendants against the documented contract and add broader ownership only if a supported-runner failure demonstrates the need. Paid model calls are not required for deterministic transport and acceptance proof.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R11 Completed-run decisions — LIFE-01

Explicitly reject new authority decisions on completed runs while retaining permitted late callbacks that only record evidence. Test both through the production command and durable event path. Preserve failed/cancelled behavior. Describe this as an explicit invariant safeguard unless a reachable violation is reproduced.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R12 Unused alternatives — STRUCT-03, LIFE-05

Check references, dynamic registration, and supported external-consumer contracts for the unused detector registry helpers and legacy finalization example. Remove confirmed unused code; use an explicit compatibility decision where consumers remain. Verify live tool detection, runner discovery, public imports, and prompt generation. Uncertain reachability must remain visible rather than being labeled proven dead.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## R13 Shared budget constraints — CONTRACT-01

Share the runner-start bounds while retaining validation at both the API and stored-configuration boundaries. Test accepted and rejected boundary values through each, and verify durable budget enforcement. Keep one owner of the counter and preserve current semantics.

Mechanical procedure: establish the stated counterexample (or valid baseline for safeguards/refactors), run the real owning boundary with disposable state, verify expected behavior above, inspect durable events and public readback, then replay/restart where required. Record exact command, expected result, observed result, evidence path and tested source digests. Regression tests alone do not close product proof.

## Additional dispositions A01–A04

## Additional findings requiring an explicit disposition

These remain part of the review even though the recommendation document deferred broad changes:

- **STRUCT-05:** Trace broad projection inputs, including indirect query reads. Identify whether narrower inputs would improve a concrete contract. Prove any proposed narrowing preserves replay and immutable-state behavior.
- **STRUCT-06:** Classify the duplicated terminal-node sets by consumer meaning. Test their intended semantics and consolidate only those with the same meaning.
- **CONTRACT-02:** Map attempt-state field invariants and verify command, event, checkpoint, and replay boundaries. Fix demonstrated invalid-state admission or missing checks; justify any persisted-model redesign.
- **LIFE-04:** Establish the supported historical recovery/readback contract before removing the old reopen marker. Exercise representative historical records and document the retention decision.

Each needs an evidence-backed result: implemented fix, existing behavior proved sufficient, or an explicit owner-approved deferral. A previous “defer” label alone does not close it. Preserve unresolved decisions and missing proof in the ledger.


## Required completion gates

## Completion

Completion requires coverage of all 21 original findings, validated acceptance criteria for implemented requirements, and explicit dispositions for the additional findings. Run the repository’s required checks, including `make test`, relevant qualification/static checks, and any additional applicable gates. Record environmental limitations and baseline failures honestly; unresolved required failures prevent a completion claim. Never bypass hooks or suppress checks to obtain a pass.

The final fresh Astra Medium review must assess both the individual requirements and their interactions against the final source state. New gaps restart the augmented loop with shared revised criteria. Leave blocked requirements open if access or an owner decision prevents closure.

Deliver the implementation, updated documentation, requirements ledger, scope map, reproducible validation evidence, and final Astra review. Summarize what changed, what was proved, any compatibility decisions, and every remaining limitation. Do not replace missing proof with a clean test count or a reviewer’s assertion.

## Discovered counterexample G02 — A03 attempt checkpoint admission

The public checkpoint writer/loader currently round-trips a finalized attempt with lease generation -1 and no baseline, staged, or final evidence. Validate numeric generation and phase-local evidence at applicable command, event, checkpoint, and replay boundaries. Mechanically demonstrate rejection or checkpoint fallback to canonical event replay for that counterexample. Preserve all supported valid six-phase histories and legacy evidence carriers; no incompatible persisted union redesign is implied. Establish red/green public-boundary proof, valid phase and legacy checkpoint round-trips, admission rejection cases, and every-split replay. Missing node/lease relationships are separately assessed against the bounded codec contract. This strengthens evidence for the original A03 requirement and does not relax it.

## Discovered counterexample G03 — R01 producer ownership

A direct production writer request from an S-01 node supplying step_id S-02 must be rejected without recording a clarification or creating an obligation under the wrong task region. Validate complete run/step/task/node/execution identity against canonical node and current execution facts at the owning boundary. Exact supplied identity may not override the asking node owner. Test mismatched step and task identities and retain legitimate duplicate step-local T-01 requests, retries, verifier carry-forward, historical ambiguity behavior, and replay. Prove the rejection mechanically and independently, recording whether direct boundary or runner reachability was exercised.

## Discovered counterexample G07 — R10 owned Codex root completion

A real owned app-server process that ignores SIGTERM remains alive after RealStdioTransport.close returns. Close and successful execution completion must join/reap the owned root, with a bounded terminate grace period, kill escalation and confirmed exit; cancellation must drain physical cleanup before return or ownership release. Mechanical proof uses real processes, including cooperative and TERM-ignoring roots and cancellation during close, and the consuming CodexServerAgent path. Failed join must remain an explicit typed error rather than being swallowed. Preserve the existing host_process scope: broader detached descendant ownership is not implied. Record red/green exact PIDs, completion results, source binding and applicable regression gates.

## Discovered counterexample G10 — R01 absent/stale execution admission

The public production clarification writer accepted a planned S-02 node with fabricated execution identity while only S-01 held a lease. A modern request must reject absent, expired, or mismatched execution ownership before recording any clarification or pause obligation. Use a legitimate leased producer for accepted modern requests and prove no event/obligation on rejection. Distinguish the normal dispatcher outer admission guard from the public writer counterexample: no end-to-end unauthorized runner exploit is inferred from the direct probe. Preserve supported historical replay separately; do not weaken current producer identity to make unleased test fixtures pass. Independently prove both tasks and their retry/verifier answer carry-forward through real leased dispatch, plus compound UI badges/navigation/serialized answers. Historical stored fixtures may separately prove readback/UI but do not prove authorized modern producer admission.

## Discovered counterexample G11 — R01 joined verifier dispatch

A real leased production GraphRunDriver case asks and answers S-01/T-01, uses the clarification pause/resume path to create a genuine second attempt, dispatches its verifier, then asks and answers S-02/T-01. Dispatch of the second verifier must succeed and receive only S-02 answers, rather than repeatedly failing with ambiguous bare-task clarification ownership. Preserve the complete step identity in every builder, retry, verifier and prompt consumer, including inferred canonical verifier node metadata. Mechanically prove both tasks finish with the intended answers, no cross-task carry-forward, and durable replay/restart consistency. This is an interaction counterexample within the existing full R01 criteria, not a scope reduction.

G11 evidence clarification: the original script delivered a first verifier C, but did not complete a semantic C-to-revision-to-A loop. After the identity fix, its forced-C branch exposed a missing scripted recovery planner in the disposable fixture; that timeout does not prove a product defect. Use a complete injected recovery fixture for any semantic revision claim, and a successful both-task control for compound ownership and pause/resume retry carry-forward. R04 representative revision/outcome criteria remain unchanged.


## v8 owner-approved historical retirement

The owner approved “retire the legacy runs” after reviewing retirement-policy-proposal.md/json. R03 must apply exactly the58 manifest legacy IDs as durable operational retirement: preserve canonical event/journal audit, suppress operational list/detail readback, reject start/resume, preserve branches/worktrees, retain all38 graph histories unless canonical deletion excludes them. Prove both fresh and populated/repeated bootstrap/replay through real disposable copied corpus and actual API boundaries; unrelated/new legacy IDs and graph-mode ID collisions must not be silently retired. No live production mutation is authorized by this implementation pass. All prior criteria remain.


## v9 dynamic task progress gap

G22: Dynamic graph regions must expose the canonical effective retry limit and map retry exhaustion to failed status just as declared regions do. Retain exact graph disposition/current attempt/history and unavailable distinction. Pending clarification counts and step badges must reflect exact generated task/step ownership where canonical obligations exist, including planner fallback display placement. Use bounded maintained public read models; never repair/replay from API readers or infer authority from UI. Establish supported actual API counterexamples and interacting generated/declared compound identities, validate live/rebuilt current and terminal history, and independently verify downstream API/UI. Historical accepted history is a supported readback surface; do not claim historical fixtures prove modern planner admission. All prior full criteria remain.


## v10 fresh review interaction closure

G22 and G23 are distinct findings from astra-final-review-v8.md. Verify generated active/revision/exhausted progress through actual API and downstream UI, including a region generated through production scripted planning and replay where supported; do not present direct historical carriers as planner-admission proof. Unknown/unbounded retry limits must not be fabricated as1. G23 must prove exact counts and displayed-group badges for same-name generated tasks, actual pending-badge clicks and serialized compound answer URLs, stable compound React keys on updates, inspector/activity isolation, and replay. Keep declared-task behavior and current-attempt grade provenance intact; no run-global task-ID uniqueness. Correct and mechanically inspect the supported ToolDetector/RunnerFactory architecture map (G24/R12). Preserve exact58 retirement evidence. All earlier complete criteria remain.


## Corrective pass v11: G25/G26 (R04)
Full prior criteria and original implementation prompt remain authoritative. Builder and independent validator must acknowledge this exact file SHA before work. Five attempts maximum for this corrective pass.

G25: Current authoritative region and execution facts own status, disposition and blockers. Historical failed/exhausted nodes remain visible as history but cannot override active, accepted/superseded, or pending-but-runnable replacement work. Prove actual API and actual RunBoard rendering for these interacting cases, preserving intentional worker/verifier attempt, grade and budget provenance without inventing a global task counter. Multiple worker/verifier pairs in one region are supported by actual planner admission. Readers stay bounded and repair-free.

G26: Canonical typed exhaustion classification must survive maintained storage and drive current readback independently of display reason. Reproduce actual GraphController.agent_died at exhausted budget with process_exit and different reason wording; also cover the other applicable runtime exhaustion producer and supported historical carriers. Prove durable acceptance, replay/explicit owner rebuild, actual public API and UI. Preserve ordinary non-exhausted infrastructure failure behavior and G25 replacement behavior. A seeded reason-string-only test is insufficient. If adding a maintained read model field requires a contract revision, demonstrate honest old-cache unavailability and recovery through the existing maintenance owner, never API read repair.

Retain the independent Astra v10 report and counterexamples; add behavioral failing tests before code changes, then independent product proofs. Run affected regression checks and required final gates. Reconcile all17 requirements/all21 findings and obtain another fresh Astra Medium full-target final review until clean. Docker remains explicitly unproven under the original unavailable-environment disposition; no paid transport, production database mutation, commit or merge is required.


## G27: cached API routes preserve per-app injected dependency ownership (R07/R08)
Combined lifecycle/API regression reproduced a real route-cache ownership failure: APIRoute objects grafted into another create_app retain the first app dependency_overrides_provider. Fix the actual route binding owner without suppressing tests/disabling cache solely to evade the failure. Real two-app override isolation and the crash-barrier route must use their own injected collaborators, preserve registration/public routes and cache intent, and remain green in both orderings with real objects/no mocks. Record red counterexample before source change. Existing v11 criteria unchanged, same builder/verifier must acknowledge this new SHA and revalidate affected routes/progress. Root owns ledger.


## Corrective pass v13 — G28/R04: superseded failure ownership across operator-action states
Fresh Astra v12 mechanically reproduced an exhausted historical worker attempt1/max1 before current worker attempt2/max3 plus current canonical needs_revision, blocked_environment or blocked_invalid_test. Current graph_state is correct but retry_exhausted disposition and historical blocker mask the operator's current state. Active control passes. Reviewer is retaining actual agent_died producer and paired current-exhaustion control; its final report/evidence supplement these exact criteria without relaxing them.

Identify current versus superseded failure ownership from retained canonical execution/provenance facts. Do not simply suppress exhaustion for every needs_revision/blocked state: a genuinely current exhaustion after a previous verification/blocker must remain visible. Preserve history/full-node details, current action reasons, outcomes/grade/budget semantics, typed cause independent of display reason, active/accepted/runnable replacement behavior and bounded repair-free reads. Do not invent a global attempt counter or silently reinterpret phase-local attempts. Cover interacting supported multi-node shared-region histories and explicit current-exhaustion paired controls with actual owning producer/durable acceptance, replay/explicit maintenance rebuild, public API and actual RunBoard rendering. Old-cache availability must stay honest if maintained data shape changes. Establish new behavior red before source edits, then independently validate. Recheck known G25/G26/G27 and revision-ready controls. No wholesale projection redesign or unrelated implementation expansion.

Both fresh builder and fresh verifier must read full original specification/all21finding scope and acknowledge this exact file SHA. Root owns criteria/ledger, fiveattempt cap for this correctionpass. Required final gates and another fresh Astra Medium full-target review follow. Production history/Git/auth/paid transport remain untouched.


## Corrective pass v14 — G29/R04: canonical current verification-report ownership
Fresh Astra v13 demonstrated that historical report reasons leak into current needs_revision/environment/invalid-test blockers, and that distinct old/current candidates with colliding phase-local verifier attempt2 are selected by node-ID lexical order. Old passed/A report can overwrite actual current failed/C grade and current attempt outcome even while canonical task state remains needs_revision; renaming old verifier changes F to C. Both full-node reports are valid retained evidence, exact candidate/report identities differ; public API, owner rebuild and actual RunBoard reproduce it. Current budget2/3 stays correct in these probes; no budget-counter defect is asserted.

Use canonical current candidate/report identity and retained provenance to choose current verification-derived blockers, grades and outcome, independent of node-ID order or phase-local attempt collisions. Keep old reports/grades/outcomes visible as history/full-node detail; do not claim old report text is a current blocker. Current action-relevant failed requirement reasons and grades remain visible, including revision-ready retry; old passed/A cannot overwrite current failed/C. Audit all displayed current progress fields through the same ownership path; preserve intentional same-attempt worker budget precedence and later verifier/current-grade unavailability semantics without inventing a run-global attempt counter. Ambiguous historical ownership must be explicit rather than arbitrary first/last choice.

Establish red tests before editing, using real current canonical candidate/report owners and matching execution provenance. Validate all3 operator-action states, old failed and old passed reports, same attempt with distinct candidates, node-ID rename invariance, actual full-node history retaining bothreports, authoritative currentreport selection and current attempt outcome, both-owner replay/rebuild and actual API/RunBoard. Exercise modern GraphController verifier acceptance where possible; distinguish supported historical carriers honestly. Retain G25–G28 typed exhausted/nonexhausted, current-versus-history, pending sibling/reused lease/late event, and G27 route isolation controls. No blanket masking or dropping all report reasons. Bounded serving facts may be extended with honest contract revision/unavailable oldcache→maintenanceowner recovery; never fullprojection/history replay or repair in API reads. No wholesale projection redesign or unrelated refactor.

Fresh Builder and fresh Verifier must acknowledge this file SHA and full original17requirement/21finding scope. Root owns immutable criteria/ledger; fiveattempt cap newpass. Required gates and another fresh Astra Medium full-target review follow. Preserve main/useroverlay/production history/auth/Git; no paid models. Reviewer final report supplies exact retained evidence without relaxing criteria. Source edits stay held until Astra v13 final binding/report completes.


## Corrective pass v15 — G30/R04: current retry metadata and report gating follow current execution ownership
Fresh Astra v14 proves a supported older verifier on candidate1 at localattempt3 followed by a real accepted GraphController current candidate2 verifier callback at localattempt2/C returns current_attempt3, max3, null currentgrade/outcome; changing only old verifier's counter to1 returns correct2/max5/C. Current candidate worker2 has max5, current verifier2 max3; both exact reports retained, both owner rebuilds and RunBoard reproduce wrong3/3/missingC. Thus historical phase-local maxima still own current metadata and wrongly gate exact currentreport. This is not a request for a global counter; current2/5/C is mechanically isolated by accepted current execution/candidate identity.

Select current attempt and budget from canonically relevant current execution/candidate/report owners, including actual active/ready work replacing historical nodes and accepted/current-candidate controls. Historical higher/lower local counters or lexical names must not change current current_attempt/max_attempts/currentgrade/currentoutcome or operator-action state. Retain all attributable history/full-node reports/outcomes. Preserve intentional same-attempt worker budget precedence (worker2/max5 versus verifier2/max3 means max5) within the relevant current work; a genuinely later current verifier3/max3 still means attempt3/max3/currentgrade unavailable until its own report. Preserve revision-ready reasons even where grade/outcome of newer unverified work is unavailable, current genuine exhaustion, pending-never-run sibling and late old output/usage controls. Never invent a run-global counter or arbitrarily use first/last unrelated node. Missing/ambiguous current ownership stays explicitly unavailable; no old numericmax fallback masquerading ascurrent.

Before code changes reproduce actual accepted current callback and paired old-counter-only permutation; cover current failed/C and current passed/accepted, active replacement and ready replacement with older higher counters/budgets. Test currentbudget selection/currentreport visibility through actual owning producer/durable storage/full-node history/publicAPI/both owner rebuilds/actual RunBoard; retain G25–G29, samecandidate/samenode callbacks, historicalreport-only compatibility and bounded101 honestavailability. Existing immutable projection/publicimport/typedPydantic/repair-free boundedreader constraints remain; if additional bounded owner facts needed use correctcontractrevision and oldcacheunavailable→existingmaintenanceowner recovery. No fullprojection/history replay on API reads or wholesale redesign.

Fresh Builder/Verifier acknowledge exactSHA/fulloriginal17requirements21findings; rootownsimmutablecriteria/ledger, fiveattemptcapnewpass. Hold all source/testedits until Astra v14 finalreport/bindingcomplete; tempredprobes allowed. Required gates and another freshAstraMedium fulltargetreview follow. No production/live/Git/auth/paid/main/useroverlay modifications. Reviewer finalreport supplies exactadditionalcontrols/evidence without relaxingcriteria.
