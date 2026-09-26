# Complete transition decision ownership

Complete the implementation described in `docs/reviews/centralize-transition-decisions-prompt.md`. All original R1–R8 requirements remain binding. This follow-up adds the review findings and specifies the remaining ownership work. Fixing the reproduced bugs alone does not satisfy the original centralization requirement.

## Starting point and workflow

The reviewed implementation is commit `cb1a5d0ce` on `codex/transition-decisions`, in `/Users/peter/.codex/worktrees/transition-decisions/task-world`. The main checkout used for this review did not contain that implementation. Verify the current branch and changes before editing. Continue in the implementation worktree if it is free, or use an isolated worktree based on the implementation branch. Do not accidentally restart from an unmodified main or overwrite someone else's work.

Read `AGENTS.md`, the original prompt, `centralize-transition-decisions-ownership.md`, and `centralize-transition-decisions-ledger.md` in the implementation checkout. Establish the current baseline and update the existing ledger. Reopen previously validated rows where these findings invalidate their evidence.

Use $mind-the-gap with fresh Builder and independent Validator roles. Pass the same complete acceptance criteria, including original R1–R8 and F1–F8 below, to both roles. Prefer mechanical verification through tests and scripts. After implementation and validation, have a fresh Astra Medium gap finder inspect the complete target, including production call paths. Any remaining gap starts another builder/validator cycle using the updated shared criteria.

Use disposable SQLite, Git repositories, files, and injected real or scripted collaborators. Do not access the live database, start a live server, or invoke paid model transport. Follow the repository's no-mocking, async-I/O, Pydantic, public-import, graph immutability, signal-routing, and commit-hook constraints. Keep unrelated state machines unchanged.

## Review evidence and limits

The prior review independently passed 595 focused tests and the transition-ownership checker at `cb1a5d0ce`. It did not rerun the complete merge gate. Independent probes reproduced these defects despite those passing checks:

| Finding | Reproduction and observed result | Required result |
| --- | --- | --- |
| F1: stale verification | A verification request loads grade A. Before its run reservation executes, another SQLite session commits grade F through `WorkflowService.set_grade`. The stale request completes both task and run; F remains persisted. | Reevaluate current evidence or explicitly reject the stale request. The older A must not authorize completion after F commits. |
| F2: obsolete terminal snapshot | Start a legacy run with a promoted `.env`, fail it, recover its task with `reset_branch=False`, resume, change the worktree value, and complete through `force_accept_task`. Worktree contains `VALUE=repaired`; canonical promotion contains `VALUE=failed-attempt`. | A new terminal transition after recovery captures the new accepted outcome's files. Redelivery of that same transition reuses its own effect identity. |
| F3: hidden runner replacement | Seed a historical paused legacy run with runner `retired`. GET advertises only `cancel`, hiding the UI Resume dialog. POST resume with `cli_subprocess` returns 202 and applies active with the replacement runner. | The UI must let the operator supply the replacement required by a legal resume workflow. No runner is selected automatically. |
| F4: human gate bypass | Create a legacy routine whose first step has `gate: {type: human_approval, require_comment: true}`. Start the run through REST and drain its signal using the disposable application's test transport. Without recording approval, POST task start returns 200 and persists `building`; the step's approval remains `None`. | Task admission and executor scheduling enforce the same required gate. Direct task start must not bypass it. |

The code inventory below establishes additional ownership gaps. It does not claim that every listed duplicate currently produces a failing product behavior. Those duplicates still violate the original requirement to remove displaced decision paths.

## F1 — Guard the evidence used by decisions

Inspect `workflow/service.py` (`complete_verification`, `_persist`, `save_run_with_completion_transition`, recovery and fan-out paths), `workflow/commands/task_run_admission.py`, and the command handlers' reservations.

`complete_verification` loads the run before `reserve_legacy_task_run`, then builds its engine from that earlier snapshot. The reservation checks run status and step index. `_persist` checks run and task status, taking expected statuses from buffered events. None of those checks establishes that the grades, attempts, approvals, or other prerequisites used by the decision are still current. A successful no-op UPDATE after a stale read does not make the preceding snapshot authoritative.

Define a guarded application contract per authority. Acquire the appropriate reservation before loading decision inputs, or validate an authoritative revision/evidence token that covers those inputs and reevaluate when it changes. Account for SQLAlchemy identity-map caching when reloading. Protect the decision through accepted writes, including every task/step record on which it depends. Event version allocation at append time is insufficient if it does not validate the version read for the decision.

Audit guards against unchanged-status races: grade/checklist changes, same-phase attempt replacement, approval or pause-diagnostic changes, step rewind, and child-result changes. Scope the implementation to facts actually consumed by the action. For external work that crosses a transaction boundary, retain durable intent/receipt handling and revalidate before accepting the result. Do not hold a SQLite writer transaction across arbitrary runner execution or replace database coordination with shared API/executor memory locks.

Remove reliance on caller-supplied snapshots or buffered `old_status` values as authority. `save_run_with_completion_transition` and other accepted-batch paths must establish that their evidence is current. Several coordinators may use the same guarded application contract; avoid unrelated policy and I/O in a universal service.

Acceptance: add the two-session grade race as a failing counterexample before fixing it. Use real SQLite and deterministic barriers in an injected collaborator or real session subclass, without monkeypatching. Prove unchanged-status stale input is rejected or reevaluated and that no stale completion event is accepted. Add representative races for other affected decision inputs and retain terminal-competitor and duplicate-delivery tests.

## F2 — Distinguish effect redelivery from a new terminal transition

In `envfiles/lifecycle.py:on_run_end`, the presence of any `RUN_END` snapshot currently suppresses capture forever for that run. This conflates a retry of one completion with a later completion after recovery. `promote_to_canonical` then reads the obsolete fixed `run_end` snapshot.

Give terminal effects a stable identity tied to the accepted transition or durable effect intent. Reuse that identity across failure, rollback, restart, and redelivery of the same operation. A later failure/completion after recovery must have a distinct identity and snapshot. Promotion must consume the snapshot associated with the accepted success. Coordinate this with the guarded application contract and the existing filesystem store; do not create a database migration framework.

Define compatibility for existing manifests and histories. Do not fabricate receipts, silently claim old evidence belongs to a new completion, or delete historical snapshots to make a test pass. Preserve worktree retention and cleanup guarantees.

Acceptance: test fail → recover → resume → modify files → complete through production service/REST paths, asserting the repaired value is promoted. Also test repeated terminal episodes and same-operation failure/retry/restart. Prove one operation does not duplicate effects and a later operation does not reuse obsolete evidence. Retain the existing file-failure and competing-terminal tests.

## F3 — Make request availability support required user input

`workflow/legacy_policy.py:available_legacy_run_actions` evaluates resume against the existing runner. `ui/src/components/dashboard/RunCard.tsx` and `RunDetail.tsx` now rely exclusively on that result. The legal request can include a replacement runner, so these are different questions: whether the user can initiate a resume workflow and whether a fully specified resume request is acceptable.

Represent that distinction in the owning request policy and its typed inputs/results. Let the UI open the resume flow and request a valid replacement when needed. Validate the effective user-selected runner and configuration at request acceptance and again at application. Preserve retired-runner compatibility, config-only changes, and the rule against automatic runner selection. Cover the analogous start case if its UI obtains runner selection after initiating the action.

Also check manual-gate availability: `skip_manual_gate` can be advertised without an executable runner, but its current handler internally requests RESUME. Define and implement the actual prerequisites in the owner so the UI advertises a usable action or a supported flow for supplying missing input.

Acceptance: pair a UI test that opens Resume and selects a replacement with a real backend test of the exact serialized request. Include GET readback, 202 acceptance, signal application, final runner/config, and rejection when required input is absent. Cover both legacy and graph resume behavior without weakening graph admission.

## F4 — Complete legacy task and step/gate ownership

Move the following decisions into the designated task/step policies or shared pure predicates. Coordinators load evidence, request semantic actions, apply accepted results, and perform effects. They must not reconstruct eligibility, destination status, or progression from status combinations.

| Current decision site | Required change |
| --- | --- |
| `runners/executor.py:_is_step_gate_satisfied` and `_find_next_task`; `workflow/engine/engine.py:start_task` | Share actionable-step selection and task-start eligibility with the step/task owner. The executor currently implements a human-gate check while direct start implements its own future-step check. Enforce the same current-step, pending-action, gate, and child/parent prerequisites at guarded application. Selection may remain a pure query over those rules. |
| `api/routers/runs.py:approve_step`; `workflow/commands/step_gates.py:handle_record_step_human_approval` | Remove the route's duplicate current-step scan and gate-type eligibility decision. The command already has an approval policy. Put eligibility, required approval evidence, and consequent progression under the owning policies. Replace the route's status/pause-reason-driven auto-resume decision with an accepted continuation intent. Apply it through the signal path and revalidate after queuing. |
| `workflow/service.py:check_submission`, `apply_submission`, `check_verification`, `complete_verification` | Remove independent task-state/no-op tables and gate-admission decisions. Share semantic admission with application, using explicit preview versus apply context where necessary. Auto-verify execution stays in the coordinator; its observed result goes to the policy. A preview is not permission to skip application-time validation. |
| `workflow/engine/engine.py:complete_verification`, `force_accept`; `workflow/service.py:execute_script_task`, `complete_recovery_skip`, `complete_fan_out_parent` | Have the step policy return the exact accepted step changes/events or typed intents. Remove callers' loops that infer `StepCompleted` from changed indices and flags. In particular, fan-out parent terminal status alone must not decide the entire step is complete when siblings or gates remain. |
| `workflow/commands/status_mutations.py:handle_legacy_run_action`; `workflow/engine/transitions.py:decide_run_completion` | Consolidate completion evidence rules. The command reconstructs `all_obligations_complete` from ORM rows, while `decide_run_completion` has its own rules for skipped steps, failed tasks, and fan-out children. Load typed facts and call one shared progression/completion predicate with documented child semantics. |
| `workflow/service.py` recovery retry/skip/abandon and fan-out start/completion methods; `workflow/engine/engine.py:force_accept` | Move additional lifecycle preconditions and cross-owner consequences into semantic decisions. For example, recovery retry currently adds a RECOVERING-only guard before a broader START_BUILDING action, and force-accept decides failed-run reopening in its caller. Give distinct domain actions explicit prerequisites; preserve intentional differences instead of deleting guards. |

Keep `engine/gates.py` and `engine/grades.py` as reusable pure evaluators where appropriate. A policy calling a gate evaluator is valid composition. Several callers independently deciding when its outcome permits a transition is the problem. Audit `require_comment`, threshold, manual-condition, and pending-action behavior against the pinned routine rather than just testing for a non-null approval object.

Acceptance: add the REST human-gate bypass test first. Prove executor selection, direct service/REST start, approval, and subsequent progression agree. Cover a missing required comment, future/completed steps, pending clarification, manual-skip cascades, backward transitions, script completion, recovery skip, and fan-out completion with an unfinished sibling. Compare the accepted event sequence and persisted state across these entry points. Record any additional observed defect separately from inspection-only risks.

## F5 — Remove duplicate run admission, no-op, and signal rules

`workflow/service.py` still owns status decisions in `start_run`, `apply_start_run`, `pause_run`, `apply_pause_run`, `resume_run`, `apply_resume_run`, `cancel_run`, `_apply_terminal_stop`, `apply_stop_run`, `apply_complete_run`, and `recover_run`. They repeat source-state checks, terminal no-ops, or diagnostic-refresh choices around the new policy. Replace these with owning request/application decisions. The policy must return the distinction between rejection, intentional no-op, accepted facts, and required continuation/effects. Do not implement idempotency through an early return that prevents the owner from evaluating the action.

Inspect these additional concrete sites:

- `runners/runtime/monitor.py:on_agent_died` still filters on ACTIVE before requesting RUNNER_LOST. Let the owner decide whether the observation is stale. Preserve graph exclusion, runner-liveness observation, and safe lock release; define the audit-only `pause_run=False` contract separately.
- `workflow/signals/consumer.py:_handle_resume` independently treats ACTIVE as stale resume and may reconstruct physical workflow ownership. Put lifecycle redelivery semantics in the owner; keep physical rearming in the coordinator as an explicit required effect.
- `_handle_activity_completed`, `_handle_activity_verified`, and `_run_is_paused` discard paused activity independently. Meanwhile `decide_legacy_task_run_admission` admits verification while PAUSED. Trace both the registered-workflow and direct-service delivery paths. If intentional distinctions depend on signal identity, delivery origin, phase, or attempt, express that context in the policy. Do not leave a second transition table in the consumer or silently erase a valid delivery.
- `workflow/signals/runtime.py:resolve_no_task_action` still maps scheduler reasons to lifecycle pause decisions. `_run_loop` chooses approval metadata and automatically resumes an `executor_not_started` pause; `run` chooses a safety-net pause on exit. Move lifecycle consequences and required evidence into named owner decisions. Retain runtime observation, loop shutdown, heartbeat, resource registration, and actual process control in the runtime.
- `api/routers/runs.py:resume_run` retains a separate STOPPING rejection. Use shared request admission, including consistent domain rejection reasons. Audit the other scoped routes, CLI compatibility paths, and task readback for the same pattern.

A status comparison used for display, selecting an execution phase, or observing resource ownership is not automatically a duplicate transition policy. For each retained check, document its responsibility and prove it cannot independently authorize, reject, discard, or advance lifecycle contrary to the owner. Request preview and application-time reevaluation must use the same rules with explicit context.

Acceptance: exercise one action matrix through policy, service, REST/CLI where applicable, action readback, and signal application. Include PAUSED and STOPPING, terminal duplicates, diagnostic refresh versus redelivery, stale runner loss, and consumer restart with missing local workflow ownership. Tests must state which differences are intentional and why.

## F6 — Preserve physical safety and graph ownership

Keep graph lifecycle decisions in the graph kernel. Preserve `graph_runtime/lifecycle_view.py`'s documented composition of canonical state, pending intent, and finalization receipts. Those distinctions are legitimate responsibilities, not reasons to fold graph and legacy into one machine. Audit graph callers for copied legality rules and use shared kernel predicates where needed.

Retain resource quiescence checks, writer registration, worktree mutation ownership, retained-worktree behavior, operator reopen authorization, resume configuration, pause diagnostics, pending-stop admission, lifecycle obligations, outbox acknowledgements, and accepted-tree finalization. Audit hardcoded `physical_stop_complete=True` arguments: name the evidence or enclosing contract that makes each assertion valid. Moving a safety check into a pure policy must not pretend that the physical effect has occurred.

Keep replay mechanical and compatible with supported histories. It must not rerun current transition policy or inspect live resources. Legacy row status must not grant graph work.

Acceptance: retain mixed-mode and stale-legacy-row tests, deterministic recovery, real subprocess quiescence proof where affected, finalization retry/receipt tests, and historical replay equivalence. Any new action/effect representation needs failure and restart evidence.

## F7 — Enforce removal of displaced decision paths

Update `scripts/check_transition_ownership_boundaries.py` and its tests to reflect the final owners. The current event-producer allowlist explicitly allows `StepCompleted` construction in several engine/service methods; shrinking those exceptions is part of completing F4. Audit public exports and in-memory `transition_*` / `check_*` compatibility adapters. Remove obsolete APIs; retain a wrapper only for a real compatibility need and only if it contributes no independent rule or unguarded persistence path.

The gate must cover the production ownership patterns found here, including duplicated gate/action decisions that emit no event themselves. Add representative violations for a new route with its own gate eligibility, a monitor choosing lifecycle legality, caller-inferred step completion, and generic or direct lifecycle writes. Keep justified creation/projector/readback exceptions narrow and explain them by function responsibility.

Choose enforceable boundaries such as scoped imports, permitted semantic entry points, and designated policy functions. The checker is a repository architecture guard, not a complete Python/SQLAlchemy analyzer. Do not spend repeated completion rounds only adding obscure equivalent syntax cases while production decision duplication remains. Preserve meaningful existing checks and document limits honestly; a passing checker is not evidence of guarded runtime acceptance.

Acceptance: representative violations fail the permanent gate, valid query/projection/resource code passes, the production scan is clean, and independent source inspection confirms the old decision paths have been removed. No blanket module exemptions or assertion weakening.

## F8 — Update the ownership record and prove completion

Update the existing ownership document, architecture documentation, and requirements ledger. Map F1–F8 to original R1–R8. List each former production decision site, its replacement owner, and each retained exception with its reason. The inventory must include run admission, task admission, actionable-step/gate selection, completion evidence, signal redelivery, effect identity, and cross-owner continuation rules. Replace broad “validated” claims with current evidence.

For each ledger row record the behavioral counterexample, final observable result, exact validation command, and implementation revision. Preserve the four reproduced defects above as acceptance tests. Add tests for the confirmed structural gaps where behavior differs, and use mechanical boundary checks plus independent inspection to verify deletion of duplicate rules that currently agree.

Run focused tests during editing, then `make test`, affected slow tests, lint/format and type checks, architectural checks, and normal required commit hooks on the final implementation. Await foreground test commands. Fix failures without bypassing hooks, weakening assertions, or classifying an observed defect as required behavior. Do not count the earlier 595 passing tests as final validation.

Deliver the completed implementation, updated ownership/transition table, removed-path and justified-exception list, current ledger, exact test evidence, and fresh independent gap review. Completion requires both behavioral correctness and identifiable policy ownership: callers supply semantic intent and evidence; designated owners decide; guarded boundaries accept; coordinators perform required effects; replay projects accepted facts.
