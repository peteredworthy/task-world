# Planner pass 1 — 2026-11-12

## Current code and scope

The September 24 review overstates the current process-ownership gap. The
September 25 replacement policy and current subprocess acceptance tests already
keep a runner alive through its awaited `execute()` call, including CLI repair
and delayed submission after a root process exits. Restart recovery stops the
exact reported root (PID, birth time, command hash); unknown identity refuses
reuse. `RunnerOwnedProcessRegistry` retains ownership until the execution wrapper
and concurrent adapter `cancel()` both finish. Deliberately detached descendants
are outside the supported runner contract. Preserve that policy.

The real missing ownership contract is deadline termination of a turn before a
submission exists. Current staged close requests apply only after durable submit.
An `asyncio.timeout` that cancels the wrapper without joining cancellation and
reported-resource cleanup does not close Q2.

`GraphExecutionBudget` currently has only `max_runner_starts`. The driver checks
durable baseline counts before granting more work. Rejection budgets exist per
attempt, but there is no run-wide rejection or wall-clock policy. The evaluation
report validates limits retrospectively; it is not an admission authority.

The existing joined fixture repository contains only a generic `CASE_SPEC.md`.
Its scripted adapter implements case-specific stimuli. Reusing that repository
for paid runners cannot prove that models can perform the task. The five-case
manifest has model assignments and outcome categories, but no frozen source,
routine, stimulus or independent oracle identity.

## One coherent implementation pass

### Runtime builder: Q1 and Q2

1. Extend the opt-in typed budget with strict bounded integers for run-wide
   rejected answers (ceiling 32), per-execution rejected answers (2), per-execution
   whole-turn time (180 seconds), whole-case time (2,880 seconds), and per-node
   runner starts (1). Keep the existing starts-only budget object compatible;
   evaluation preflight requires all fields and exact card ceilings. All API
   inputs require matching Pydantic validation.
2. Source usage from canonical baseline/rejection events. Charge distinct actual
   executions and distinct rejected ingress invocation identities, not HTTP/MCP
   redelivery. Enforce one node start across recovery and restart, not one start
   per lease. A rejected answer allowance of two means no third answer may be
   processed, even when the third would be valid.
3. Establish case and execution absolute deadlines from durable accepted start
   facts. Current-process timers use the remaining duration; a restart must not
   reset either clock. Check limits before lease/runner admission and before
   every effectful callback/staging boundary. Expiry while a gate or staged close
   is in progress must prevent accepted completion. Emit explicit durable budget
   disposition and accurate public readback; resume must not reset a spent budget.
4. Implement deadline stop using the existing owner/cancellation protocol. Close
   callback ingress first, cancel the active adapter, join the wrapper and cancel
   hook, and confirm its reported resources have exited. Until quiescence is
   confirmed keep worktree ownership and refuse recovery/finalization. Do not
   equate root exit with adapter completion, or cancel an SQLite heartbeat write.
5. Whole-turn time includes model interaction, repairs, submit/check/staging and
   adapter close. A staged-close deadline may only shorten the remaining
   evaluation execution deadline. The wrapper must await actual terminal adapter
   completion and retain the exact matching close witness.

Runtime file ownership: `config` budget aliases, API budget request schema,
`graph_runtime/run_budget.py`, `store.py`, `dispatch.py`, `process_ownership.py`,
`decision_submission.py`, `general_submission.py`, `workflow/graph_driver.py`,
required graph command/event policy boundaries, and focused runtime tests.

### Evaluation builder: Q3 and Q4

1. Store server-owned frozen input files and typed descriptors for exactly five
   cases. Each descriptor binds case ID, contract/compiler identity, model arm,
   complete limits, source file bytes/modes, routine bytes, setup/stimulus
   protocol, expected accepted tree changes and oracle implementation identity.
   Hash canonical bytes; use Git tree identity rather than a timestamp-dependent
   newly created commit SHA as the reusable source identity.
2. Use a server-owned fixture authority outside the agent-writable candidate
   checkout. Request-side manifest fields, candidate test files and result booleans
   cannot grant qualification. Reject unsafe paths, symlinks, unknown/extra files,
   stale descriptors and altered routines/check commands/model assignments.
   Verify prepared inputs before launch and again at seed/start after worktree
   preparation. Keep protected oracle bytes outside candidate source and bind
   their hash both before execution and in the evidence report.
3. Freeze substantive model-facing tasks, including the causal stimuli:
   - single batch: one specified implementation and exact output;
   - dependent batches: two declared steps with an actual dependency, consumers
     bound to the first accepted candidate;
   - correction: a frozen defective candidate and real failing check/report are
     prepared through production setup, then the paid corrective phase receives
     the complete actionable correction contract and failure evidence;
   - plan amendment: freeze an initial plan and discoverable contradictory fact,
     requiring a replacement plan independently verified before successor work;
   - verifier negative: freeze a defective effectful candidate whose substantive
     requirement fails; the model verifier must grade F, escalation must cite
     that exact verification evidence, and accepted completion must be absent.
   If setup pre-seeds a failure or plan, declare its complete event prefix and
   hash separately from measured model phases. Do not count scripted setup as
   model reliability or let a scripted adapter supply the paid model's answers.
4. The independent oracle reads actual canonical accepted records/events and
   exact Git objects. Positive cases require correct complete product, protected
   input preservation, accepted-tree finalization, exact intended paths/modes and
   drained ownership. Correction additionally requires failed candidate evidence
   causally bound to accepted correction; amendment requires accepted replacement
   plan verification before changed work. The negative case requires the exact
   grade-F report, citing escalation, blocked/paused outcome and no completion.
   Provider outage, missing tool, arbitrary check failure, unrelated grade-F or
   merely being nonterminal must never satisfy that case.
5. Expose read-only API preflight and an API-consumable prepared request/bundle.
   Bind actual create/start to its server-verified case identity; otherwise an
   optional preflight can be bypassed by submitting altered ordinary run config.
   Keep existing reliable-plan qualification grants and explicit runner selection.

Evaluation file ownership: new fixture/preflight/oracle modules and static input
assets, `graph/reliable_plan_evaluation.py`, evaluation routes/request schemas,
evaluation tests and public no-model probe. Coordinate edits to `runs.py`, schema
exports and public module facades with runtime builder.

### Joined proof: Q5

Use the exact API preparation/create/start path with real disposable Git/SQLite
state and scripted runner collaborators. The collaborators must consume the same
frozen tasks, setup/stimuli and protected oracles as a real runner. Run all five
cases. Report scripted infrastructure proof separately from paid qualification.
Five distinct measured cases compose the 80-start and 160-rejection ceilings;
the eventual batch launch owner must also enforce its absolute 14,400-second
batch deadline and fixed five-case identities. Per-case checks alone do not bound
idle time between cases or prevent replaying one case under the same batch.

## Counterexamples required before fixes

- Real API rejects booleans, strings, missing evaluation limits and every
  above-card limit; ordinary starts-only budgets still work.
- Two rejected answers, duplicate redelivery and a valid third answer: only two
  charges, no third acceptance; another node cannot escape the run-wide cap.
- Restart and operator resume retain already spent allowances and deadlines;
  one-node recovery cannot buy a second model execution.
- Runner that never submits times out; runner that submits just before expiry
  but returns late cannot finalize. Exercise an interaction with a real child
  ignoring TERM, a blocked cancel callback and repeated outer cancellation.
  No replacement writer starts until owner and child have exited.
- Delayed post-root-exit submission still succeeds within its deadline.
- Alter each frozen input/routine/check/assignment/oracle hash, use a symlink or
  extra file, or alter prepared source after preflight: public start refuses
  before any runner construction/start.
- Correct final bytes without correction/amendment provenance fail their oracle;
  generic outage or unrelated F fails verifier-negative; rewriting a candidate
  test cannot alter the independent oracle verdict.
- A full no-model public-path run proves all five fixed outcomes, exact accepted
  files, budget readback and zero leftover owners/leases/outbox; required full
  gate and static/boundary checks pass.

No model launch is part of this task. The existing model strings are fixed
historical assignments; silently replacing unavailable models would alter the
evaluation arm. A launcher should refuse an unavailable arm and present the
concrete frozen card for separate execution authorization.
