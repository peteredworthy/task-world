# Task Revision Loop (Model B)

Phase 1 merged into main on 2026-12-03. Task units are the default for new
fixed-routine runs. Builder checkpoints preserve unfinished work within a
review revision. Routines with planner steps remain on the existing path
until Phase 2 supports them. Tier A drives a real `codex app-server` with a
scripted model in CI. In Tier B, units finished all three B2 runs. The live
GardenGame follow-up completed on 2026-12-03 with passing candidate checks and
independent verification. [GardenGame completion evidence](#7-gardengame-live-completion-2026-12-03)

The next implementation slice declares task units from accepted planner patches.
[Phase 2](#phase-2-planner-built-graphs)

Origin: RCA of run `f6a543f9` (quick-change, GardenGame, r245).

## Problem

When a task's verification fails, the graph today does four things wrong:

1. The verifier node still reaches `completed`. Step-order edges depend on
   `completed`, so the next step starts on top of rejected work
   ([compiler.py:243](../../src/orchestrator/graph/compiler.py),
   [scheduler.py:168](../../src/orchestrator/graph/scheduler.py)).
2. Repair is not triggered by the failing verdict. A controller sweep creates an
   LLM gap planner, but only when nothing is leased or ready
   ([schedule.py:1085](../../src/orchestrator/graph/commands/schedule.py)). That
   planner then has to author a new worker/verifier pair in
   `corrective_work_region`, so the original identities are abandoned.
3. A builder that exits without submitting is treated as a crash
   (`runner_died`). Its work is rolled back to the attempt baseline and retried
   from scratch with a one-line note
   ([dispatch.py:3998](../../src/orchestrator/graph_runtime/dispatch.py),
   [prompts.py:1475](../../src/orchestrator/graph_runtime/prompts.py)).
4. The routine's `retry.max_attempts` was the revision budget in the legacy
   design
   ([01-ARCHITECTURE.md:318-347](../intent/01-ARCHITECTURE.md),
   [config/models.py:274](../../src/orchestrator/config/models.py)). The
   compiler now writes it into every worker, verifier and check as the
   *crash-retry* budget ([compiler.py:752, 1012, 1093](../../src/orchestrator/graph/compiler.py)).

The dependency machinery (step-order edges, readiness, input bindings, final
checks) is keyed on node identity. Model A (new nodes per attempt) needs every
consumer to resolve "the task's result" through region lineage. That lookup has
produced the stale-identity family three times: the July 4 final-check pin, the
`needs_revision` strand, and this run.

## Decision

A task is a fixed set of nodes, called a **task unit**: one worker plus the
evaluators bound to its candidate. A failing evaluation reopens the same unit
for another attempt. The unit's nodes reach `completed` only when the task
region is accepted, so `completed` means accepted and is final.

The gap planner stays, but only as escalation after the revision budget runs
out. It is not allowed to create replacement nodes.

```text
worker ──candidate N──► verifier ┐
       └──candidate N──► checks   ┴─► unit outcome for candidate N
                                         │
          ┌──────────── fail, budget left┤
          ▼                              │ pass + region accepted
   worker: submitted → ready (N+1)       ▼
   evaluators: submitted → planned    all members → completed
                                         │
                                         ▼
                                   next step ready
```

## Node States

This adds one node state, `submitted`.

| State | Meaning | Applies to |
|---|---|---|
| `submitted` | This node's execution delivered its output. The unit has not decided the outcome yet. Not terminal. | Unit members only (worker, verifier, checks) |
| `completed` | Accepted. Never changes again. | All nodes |

- **Worker:** `running → submitted`. It then goes to `ready` (revision N+1) or to
  `completed` (unit closed).
- **Evaluators:** `running → submitted`. They then go to `planned` (waiting for
  candidate N+1) or to `completed` (unit closed).
- The terminal set at [graph/callbacks.py:62](../../src/orchestrator/graph/callbacks.py) is
  unchanged. Every reopen edge leaves `submitted`, never `completed`.
- Nodes outside a declared unit (planners, gates, reliable-plan nodes) keep
  today's semantics.

Rejected names:
- `awaiting_child`: evaluators are downstream peers, not children, and
  parent/child oversight vocabulary was deleted from the graph.
- `awaiting_verdict`: too specific. Checks and gates also decide a unit.
- `pending_acceptance` would also work. `submitted` was chosen because it states
  what the node did and matches the legacy `task_submit` vocabulary.

## Flows

### Pass

1. Worker attempt N submits candidate `candidate-<stem>-<N>` and goes to
   `submitted`.
2. The evaluators bind to candidate N, run, record a result, and go to
   `submitted`.
3. The command whose events flip the region to `accepted` in
   `_derive_task_states` also emits `task_unit_closed`. Every member goes to
   `completed` in that same command.
4. The step-order edges are satisfied and the next step becomes ready.

A pending human gate on the task keeps the unit in `submitted` until the region
is accepted. No special case is needed.

### Failed verdict or failed required check

1. The command that accepts the **last outstanding** evaluator record for
   candidate N checks the unit outcome. Per D2 the unit waits for every
   evaluator on candidate N, so revision N+1 gets every finding at once. A
   failing record never revokes sibling evaluators that are still running.
2. If any result failed and revision budget remains, the controller emits
   `task_revision_opened` in that same command:
   - **Worker:** goes `submitted → planned`, and the scheduler promotes it to
     `ready` on the next tick through the normal readiness checks. Its revision
     becomes N+1, its next candidate id is `candidate-<stem>-<N+1>`, and its
     base snapshot is candidate N's snapshot (see Identity Rules). The failing
     records are recorded on the revision (`source_record_ids`), and the
     worker's prompt reads them from there (slice 2). No new input port is
     needed.
   - **Evaluators:** go `submitted → planned`. Their `candidate_under_test` and
     `file_state` bindings are cleared, so they wait for candidate N+1.
3. The worktree already holds candidate N, because nothing else could have
   written to it. Restoring to the base snapshot is therefore a no-op. The work
   continues and is not rolled back.

### Builder continuation and pause

1. After a clean exit without submit, an interrupted build stops at its
   execution boundary. The runtime joins the writer and saves its worktree
   under a private Git snapshot ref.
2. `task_builder_checkpointed` records the snapshot, current review revision,
   reason, bounded report and changed-path summary. The kernel closes the
   attempt, revokes the lease and gives the same worker the checkpoint as its
   next build base. The candidate ID, review number and crash budget stay fixed.
3. A clean exit with changes requeues the builder. An unchanged worktree, an
   operator pause, a clarification request or a blocked validation environment
   suspends it. Resume returns it to planning in the same revision. A repairable
   pre-submit check failure can requeue from its own checkpoint after a clean
   return. A crashed runner still restores to its execution baseline.
4. Other writers wait while the shared run worktree holds the builder's private
   work. Review consumes a candidate only after a successful submission.
   Escalation receives the recent builder reports and changes alongside the
   independent review findings.

Slice 3 originally staged incomplete candidates and counted each clean exit
as a review attempt. The runtime now uses checkpoints. The old event and
candidate payloads remain valid for replaying existing runs.

### Crash, boundary mismatch, or corrupt staged artifact

The existing `request_runner_recovery` path stays as it is. It restores to the
attempt's base and requeues the same node, consuming the **crash budget**.

The base for revision N+1 is candidate N, not the run baseline. A crash during
a revision therefore keeps the previous attempt's work.

### Revision budget exhausted

1. Emit `task_revision_exhausted`, then create one escalation planner for the
   unit (see Escalation).
2. Unit members stay in `submitted`, so the next step cannot start.

## Events

| Event | Emitted by | Payload (key fields) |
|---|---|---|
| `task_unit_declared` | compiler | `unit_id` (= task_region_id), `worker_node_id`, `evaluator_node_ids`, `revision_budget`, `crash_budget` |
| `task_revision_opened` | controller, same command as the deciding record | `unit_id`, `revision` (N+1), `reason` (`failed_evaluation` / `incomplete_submission` / `escalation_directive` / `operator`), `source_record_ids`, `base_candidate_id`, `next_candidate_id` |
| `task_builder_checkpointed` | after the runtime joins the builder | `unit_id`, `revision` (the current one), execution and snapshot identity, reason, report, changed-path summary, pause disposition |
| `task_unit_closed` | controller, same command as region acceptance | `unit_id`, `accepted_candidate_id`, `revision` |
| `task_revision_exhausted` | controller | `unit_id`, `revision`, `source_record_ids` |
| `task_revision_directive_applied` | controller, on an accepted escalation directive | `unit_id`, `directive_record_id`, `budget_extension` |

Each unit event is accompanied by explicit per-member `node_state_changed`
events in the same command. Existing consumers (UI, driver, callbacks) read
those events and need no knowledge of units to stay correct.

## Identity Rules

- **Candidate ids are per revision.** Today the worker payload fixes
  `candidate-<stem>-1` ([compiler.py:627](../../src/orchestrator/graph/compiler.py)).
  Verdict lookup, check citation and `rejected_candidate` snapshot resolution
  all key on candidate id
  ([projections.py:7140](../../src/orchestrator/graph/projections.py),
  [schedule.py:418](../../src/orchestrator/graph/commands/schedule.py)).
  Reusing the id makes attempt N's verdict ambiguous against attempt N+1's
  work. The `task_revision_opened` reducer sets the worker's `candidate_id` to
  `candidate-<stem>-<N+1>`.
- **Evaluator bindings reset on reopen.** The candidate ports use `bind_first`
  by default, so once the binding is cleared the next candidate binds through
  the existing `input_bound` path
  ([contracts.py:326](../../src/orchestrator/graph/contracts.py)).
- **The base snapshot is per revision.** The reopening command emits
  `node_authority_changed` for the worker with
  `base_snapshot_selection = explicit_snapshot` and candidate N's file-state
  snapshot. This is the continuation mechanism validation-environment recovery
  already uses. `rejected_candidate` was rejected during slice 1 because it only
  resolves candidates with a failed *verifier* verdict, so a check-only failure
  would have left the worker without a base.
- **Execution ids** are already fresh per lease
  ([schedule.py:344](../../src/orchestrator/graph/commands/schedule.py)). Late
  callbacks from attempt N are rejected by the lease and execution checks
  ([graph/callbacks.py:84](../../src/orchestrator/graph/callbacks.py)).
- **Region derivation already supports this.** Region acceptance already scopes
  checks to the latest candidate
  ([projections.py:6897](../../src/orchestrator/graph/projections.py)), and
  failure supersession already accepts a later pass in the same region
  ([schedule.py:1186](../../src/orchestrator/graph/commands/schedule.py)).
  `_derive_task_states` needs no new semantics.

## Budgets

- **Revision budget:** per unit, equal to the routine's `retry.max_attempts`,
  with a default of 3. Revision 1 is the initial build. Rejection of a
  submitted candidate uses a review revision.
- **Builder cycles:** checkpoint events count hand-backs within the active
  review revision. A hand-back with an unchanged worktree pauses for resume.
- **Crash budget:** per node per revision, a system default of 3
  (`DEFAULT_EXECUTABLE_NODE_MAX_ATTEMPTS`). A crash retry never increments the
  revision count.
- **Compiler change:** stop copying `task.retry.max_attempts` into node
  `max_attempts`.
- **As built (slice 4a):**
  - Unit runs compile their members' `max_attempts` as the crash budget (3).
    Runs without units keep the routine's value, with its historical meaning.
  - Reopening resets each member's `attempt_number` to 1, so the existing
    recovery code budgets crashes per revision unchanged.
  - Candidate records carry the revision as `attempt_number` (slice 2).

## Escalation

1. `task_revision_exhausted` creates one escalation planner per unit per
   exhaustion. It is built from the contract registry; this depends on fixing
   defect 1, where planner `inputs` are hand-written. Its inputs are:
   - the routine snapshot
   - the task spec
   - the unit's full revision history: every verdict, check result and
     incomplete note
2. The planner may output exactly one of:
   - `revision_directive`: guidance appended to the worker objective for later
     attempts, plus `budget_extension` (at most 2, once per unit). This leads to
     `task_revision_directive_applied` and then `task_revision_opened` with
     reason `escalation_directive`.
   - `operator_required`: a stated reason.
3. Any of the following opens a typed operator gate,
   `task_revision_exhausted`:
   - `operator_required`
   - an escalation planner failure (contract error, crash budget exhausted)
   - a second exhaustion

   The run pauses with that typed reason, not "graph has failed node(s)".
   Operator actions:
   - extend the budget with guidance
   - accept the current candidate
   - cancel the run
4. Escalation never creates executable nodes inside a unit region, so the
   compiled edges stay valid.

**As built: the operator gate (slice 4b).** Peter chose the full surface
(kernel, API, CLI and UI) and the order gate first, then planner. Since 4c,
the operator sees a unit only after its escalation planner declines or fails.
- **Typed pause.** Once nothing is ready or leased, the driver's blocked
  reason names exhausted units as `task_revision_exhausted: <unit> (<worker>
  after N/M revisions)`. The run pauses with that typed reason, not
  `graph_blocked`.
- **Operator command.** `resolve_task_unit` takes one of two actions:
  - `extend` emits `task_revision_directive_applied` (source `operator`,
    `budget_extension` 1–10, optional `guidance`), which raises the unit's
    revision budget. It then reopens the unit with reason `operator`, using
    the exhausted findings as its sources.
  - `accept` emits `task_unit_closed` with `accepted_by: operator` and
    completes the members. The region counts as accepted, and failing check
    results there no longer block run completion.

  Cancel is the run's existing cancel action.
- **Guidance.** It reaches the worker's revision packet. It does not reach
  the verifier.
- **Read surface.** The decision read model carries `exhausted_units`, so
  the server reads them without replay. Pending actions include
  `task_unit_exhausted`, with the attempts used, the current candidate and up
  to five findings. Step summaries mark the task.
- **HTTP.** `POST /api/runs/{run_id}/graph/units/{unit_id}/resolution` takes
  `{action, budget_extension, guidance, reason}`. It resumes a run paused for
  this reason once no unit is still waiting.
- **CLI.** `orchestrator runs resolve-unit <run> <unit> extend --by N
  [--guidance ...]` or `... accept [--reason ...]`.
- **UI.** A Task-needs-a-decision dialog lists the findings and offers Extend
  (attempts plus guidance), Accept (with a confirmation dialog) and Cancel
  run (with a confirmation dialog).
- **Run config.** New fixed-routine runs save `task_units: true` by default.
  API callers can explicitly send `task_units: false` in `config`. The driver
  seeds the saved choice. Routines with planner steps still refuse `true`
  until Phase 2.

**As built: the escalation planner (slice 4c).**
- **Creation.** The first exhaustion emits `task_revision_exhausted`, then
  creates `escalate-<worker>` (kind `oversight`, role `escalation_planner`)
  and emits `task_revision_escalated`. The unit is `escalating` until the
  planner finishes. A unit escalates once; a second exhaustion goes straight
  to the operator. With no candidate snapshot there is nothing to judge, so
  the unit also goes straight to the operator.
- **No inputs, unlike the plan above.** A node that binds the routine
  snapshot has its interaction contract resolved at dispatch, and that
  requires the contract to declare the input as required. The `oversight`
  contract does not, so dispatch failed with defect 1's error ("decision
  target does not declare its canonical routine snapshot input"). The
  planner now declares no inputs. Its brief comes from the projection
  (`task_unit_escalation_brief_view`): title, task context, attempts used and
  budget, and each revision's findings. Its workspace is the latest
  candidate's snapshot, set with `node_authority_changed` and
  `explicit_snapshot`, because node payloads cannot name an explicit
  snapshot. Defect 1 in controller recovery planners was fixed separately;
  see the slice list.
- **Contract.** The `oversight` contract allows role `escalation_planner` and
  gained an optional `file_state` output. The runtime captures every
  dispatched agent's worktree boundary, and without the port the submission
  was rejected as an unknown output port. This affected any oversight node
  dispatched at runtime, not only this one.
- **Output: a `recovery_plan`, not new record types.** The planner reuses the
  advisory submission path instead of the `revision_directive` and
  `operator_required` records planned above:
  - `retry` emits `task_revision_directive_applied` (source
    `escalation_planner`, `budget_extension` 2, the plan's reason as guidance,
    `directive_record_id`). It then reopens the unit with reason
    `escalation_directive`.
  - Any other action, or a failed planner node, returns the unit to
    `exhausted`. The plan record is added to the exhausted findings, so the
    operator sees why the planner declined.
- **Prompt.** It states the attempts used, applies the D7 skepticism rules,
  says when to retry and when to pause, and includes a JSON packet of the
  revisions and the latest findings.
- **Bug found on the way (slice 2).** The policy pass reduced the command's
  events at position -1 before deciding. Snapshot authority orders verdicts
  by position, so the first candidate's verdict looked newest. Revision 3
  would have restarted from revision 1's files, and the planner saw no
  current snapshot. The pass now reduces events at the positions they will
  be appended at, and a test pins it.
- **Tests.**
  - Kernel: the planner is created first, a retry grants two attempts with
    its guidance, a unit escalates once, and a failed planner hands the unit
    to the operator.
  - The third revision starts from the second candidate.
  - The prompt contains the brief.
  - The graph_qualification e2e test dispatches the planner through the real
    runtime, and the retried unit closes at revision 2 of 3.
  - The driver test pauses for the operator after the planner declines.
  - The API tests have the planner decline first.

## Prompts

- **Worker revision N+1:** a `revision` packet replaces the one-line
  `prior_attempt_failure`:
  - `number` and `of`, `reason`
  - `findings[]`, each one of:
    - a rubric grade with its reason and remediation
    - a failed check's id, command and bounded output tail
    - an incomplete note with the final message

  Instruction: the previous attempt's work is in the worktree; continue from it
  and address every finding.
- **Verifier revision N+1:** `previous_findings` from the verdict on N, to
  re-check. It still grades the full rubric (D7).
- **Skepticism toward previous findings (D7).** The verifier treats
  `previous_findings` as claims to re-test, not as requirements. The aim is to
  stop functionality creep: a later attempt must not fail for a requirement
  that was never in the original task. The prompt states:
  - The grading authority is the original task spec and the rubric. The
    previous verdict is not an authority.
  - For each previous finding, first decide whether it traces to the spec or
    the rubric. If it does not, drop it and say so in the verdict. Do not
    carry it forward.
  - A finding that does trace back is re-checked against candidate N+1:
    resolved, still open, or regressed.
  - A new failing finding on N+1 must cite the spec or rubric item it rests
    on.
  - The worker packet carries the same framing. The worker addresses findings
    that trace to the spec and may contest one that does not, giving a reason
    in its submission.
- Packet sizes are bounded by the existing prompt budget helpers.

**As built in slice 2**, which differs from the draft above in these ways:
- **No remediation field.** Verifier grade rows carry only requirement id,
  grade and reason, so a verifier finding is its failing grades and reasons.
- **The worker cannot contest a finding yet.** Compiled workers submit with no
  arguments, so nothing they say reaches the verifier. The worker is told not
  to build what the task never required, and the verifier's rule to drop
  untraceable findings carries D7 on its own. A contest channel (an optional
  note on the submission, carried in the candidate record the verifier
  already reads) is a follow-up.
- **The verifier sees only verifier findings.** Checks re-run themselves.
- **Crash feedback is scoped to the current revision.** `prior_attempt_failure`
  stays for crash retries within a revision, but a failure from an earlier
  revision is never shown again; that revision ended in a submission.
- **Bounding.** The packet is capped at 12,000 characters, and each text field
  at 1,200. A long verifier report keeps its leading grades and counts the
  rest (`omitted_grades`). Only a finding that cannot fit at all is dropped
  and counted (`omitted_findings`).

## Invariants

These are checked after every kernel command in tests, using the invariant
oracle from the RCA testing proposal.

| ID | Invariant |
|---|---|
| I1 | A unit member never leaves `completed`. |
| I2 | A unit member is `completed` if and only if its region is `accepted`. Step-order soundness follows from this. |
| I3 | A failed candidate has an open revision (which may have a suspended builder checkpoint), a live escalation planner, or an open `task_revision_exhausted` operator gate. |
| I4 | Candidate ids are unique per unit, and every evaluator record cites the unit's current candidate. |
| I5 | Revision N+1's base snapshot is candidate N's snapshot. |
| I6 | The revision count is at most the budget plus any extension. Crash retries never increment it. |
| I7 | Compiled step-order and final-check edges reference only declared unit members (or non-unit nodes). Escalation emits no executable nodes in unit regions. In phase 2, a planner patch may declare new units, but it never adds executable nodes to an existing unit's region. |

## Code Map

| Area | Change |
|---|---|
| [graph/compiler.py](../../src/orchestrator/graph/compiler.py) | Emit `task_unit_declared`. Make the candidate id template per revision (line 627). Split the budgets (lines 752, 1012, 1093). |
| [graph/models.py](../../src/orchestrator/graph/models.py), event and payload registries | Add the new events and the `submitted` node state. |
| [graph/projections.py](../../src/orchestrator/graph/projections.py) | Reducers for the unit events. Add incomplete candidates to snapshot authority. |
| [graph/commands/callbacks.py](../../src/orchestrator/graph/commands/callbacks.py) (around 1374, and the check-result accept path) | After accepting an evaluator record, run the unit-outcome decision (close, reopen or exhaust) in the same command. |
| [graph/commands/schedule.py](../../src/orchestrator/graph/commands/schedule.py) | Skip `_failed_verification_recovery_events` and `_failed_check_recovery_events` for declared-unit regions. |
| [graph_runtime/dispatch.py](../../src/orchestrator/graph_runtime/dispatch.py), [graph_runtime/completion.py](../../src/orchestrator/graph_runtime/completion.py) | Capture a private checkpoint for an unfinished builder after its execution is quiescent. |
| [graph_runtime/prompts.py:1475](../../src/orchestrator/graph_runtime/prompts.py) | Revision packets. |
| [workflow/graph_driver.py](../../src/orchestrator/workflow/graph_driver.py) | Treat a quiescent graph with `submitted` members and no open revision, escalation or gate as an I3 violation, and fail loudly. Done: a typed `task_unit_undecided` pause (see the audit under slice 5). |
| [api/presenters/graph_steps.py](../../src/orchestrator/api/presenters/graph_steps.py) | Show "revising N of M". |
| About 70 `== "completed"` checks across 25 files | Audit where "execution finished" is meant. Unit members must also accept `submitted`. Done: no phase-1 changes needed; phase-2 items listed in the audit under slice 5. |
| Phase 2: [graph/commands/patches.py](../../src/orchestrator/graph/commands/patches.py) (`apply_patch_command`) | Emit `task_unit_declared` when an accepted patch creates a worker and evaluators sharing a task region. |
| Phase 2: [graph/patch_validator.py:938](../../src/orchestrator/graph/patch_validator.py) | Reject patches that add executable nodes to an existing unit region. A gap planner for a unit region is never created (the unit reopens instead), so `corrective_work_region` remains for non-unit regions only. |
| Phase 2: [graph/reliable_plan_amendment.py:464](../../src/orchestrator/graph/reliable_plan_amendment.py), [graph_runtime/horizon_templates.py:167](../../src/orchestrator/graph_runtime/horizon_templates.py) | Planner-authored work regions declare units. Corrective regions for unit failures are retired. |

## Compatibility

- Units exist only in runs whose compile emitted `task_unit_declared` (phase
  1), or that contain an accepted patch emitting it (phase 2).
- Old event logs replay unchanged.
- Runs keep their saved mode. Pre-existing runs without a `task_units` setting
  use Model A. The default is applied during run creation, before any graph
  events are written.

## Slices

D6 sets the target: compiled routines **and** planner-built graphs. Planner-built
graphs are the reason for model B, because fixed graphs already work without
it. The work is sequenced in two phases. Phase 1 gets the loop working on
compiled routines, where the topology is fixed. Phase 2 then extends it to
graphs that grow.

### Phase 1: compiled routines

1. **Kernel (pure).**
   - `task_unit_declared`, the `submitted` state, and close/reopen in the
     command layer
   - per-revision candidate ids, binding reset, per-revision base snapshot
   - the I1–I7 oracle and a state-machine test

   No runtime changes.

   **Status (2026-11-30): implemented** on branch `claude/task-revision-loop`
   (commit 3724d4d62). How it landed:
   - **One choke point.** `apply_task_unit_policy`
     ([graph/commands/task_units.py](../../src/orchestrator/graph/commands/task_units.py))
     runs on every command's output inside `apply_command`. It rewrites a unit
     member's `completed` to `submitted`, then closes, reopens or exhausts any
     unit whose members have all delivered. No producer of completion events
     (callbacks, runner finalization, recovery) needed to change.
   - **Opt-in.** Units exist only when `compile_routine(..., task_units=True)`
     or `seed_run(..., task_units=True)`. Live runs are unchanged until the
     runtime slices land, because the runtime still reads the worker's
     compile-time `candidate_id` from its node payload
     ([graph_runtime/prompts.py:2977](../../src/orchestrator/graph_runtime/prompts.py))
     and about 70 `== "completed"` checks are unaudited. (Slice 2 fixed the
     candidate id.)
   - **I4 is enforced, not only checked.** A unit worker that delivers any
     candidate other than its current revision's is refused with
     `command_rejected`.
   - **Unit regions never get recovery planners.** `_current_failed_*_results`
     in [schedule.py](../../src/orchestrator/graph/commands/schedule.py) skip
     them, so this slice already covers the unit half of slice 5's cleanup.
   - **Projection checkpoint schema 28 → 29** (`TaskProjection.unit`).
   - **Not yet:**
     - The crash budget is declared but not enforced; the budget split is
       slice 4. Reopen still bumps the worker's `attempt_number`.
     - Exhaustion leaves the members `submitted`, and the driver sees a
       quiescent graph. The typed gate is slice 4.
   - **Tests.**
     - [test_graph_task_units.py](../../tests/unit/test_graph_task_units.py):
       ten scenarios and a Hypothesis state machine, with the I1–I7 oracle
       ([graph_task_unit_harness.py](../../tests/unit/graph_task_unit_harness.py))
       checked after every command.
     - [test_graph_task_units_store.py](../../tests/integration/test_graph_task_units_store.py):
       the loop through the real controller and SQLite store, with stored
       events replaying to the live projection.
     - Mutation check: removing the reopen fails I3, and removing `submitted`
       fails I2.
2. **Prompts.** Worker and verifier revision packets.

   **Status (2026-12-01): implemented** on `claude/task-revision-loop`. See
   "As built in slice 2" under Prompts.
   - **Runtime candidate id.** `_output_records_for_submit` takes the worker's
     candidate id and attempt number from the unit (`task_unit_worker_candidate_view`),
     so production dispatch delivers `candidate-<stem>-<N>`. This was the main
     blocker for live runs.
   - **What I5 does at runtime.** Continuation holds by construction: nothing
     else writes the worktree between revisions, and crash recovery restores
     to the execution's own baseline, which already holds candidate N. For a
     worker, the lease's base snapshot is recorded lineage. It does not drive
     a restore. I5 therefore makes revision N+1's file state record its base
     as candidate N rather than the run baseline.
   - **Tests.**
     - [test_graph_task_unit_prompts.py](../../tests/unit/test_graph_task_unit_prompts.py):
       revision packets, the revision candidate id, no packet on attempt 1,
       crash-feedback scoping, and bounding.
     - Two `graph_qualification` e2e tests in
       [test_graph_runner_e2e.py](../../tests/integration/test_graph_runner_e2e.py)
       through production dispatch with scripted runners and a real git
       worktree:
       - A failed verdict reopens the builder. Attempt 2 starts with attempt
         1's file present and the revision packet in its prompt. The unit
         closes on candidate 2, and the recorded lineage runs from candidate 1.
       - A crash inside revision 2 retries on candidate 1's work, and the
         crash appears as this revision's prior failure.
     - `test_graph_runner_verifier_fail_needs_revision` asserts the recovery
       region by its real id (`recovery-<region uuid>`), not a stale literal.
     - Mutation checks:
       - Dropping crash-feedback scoping fails the prompt test.
       - Dropping the reopen's base-snapshot change fails the lineage
         assertion.
   - **At this slice.** Units were opt-in while the `completed` audit,
     incomplete submissions, typed gate and budget split were in progress.
3. **Incomplete submission.** The runtime path for a clean no-submit. Depends on
   defect 3: boundary manifests must move out of inline event payloads,
   otherwise more than about 150 changed paths cannot be staged.

   **Status (2026-12-01): implemented** on `claude/task-revision-loop` in three
   commits:
   - **Defect 3, runner manifests** (f26afd251). A boundary manifest over
     8 KiB is written once as `runner_boundary_manifest_recorded` chunks keyed
     by its entries hash. The baseline, staged, witnessed, finalized, mismatch
     and recovery events reference it. The projection resolves references
     before the boundary reducers run, so recovery derivation is unchanged.
   - **Defect 3, file-state inventories** (7cc2caf5c). An inventory over
     20 KiB is written once as `file_state_paths_recorded` chunks. The hash
     keeps inventory order, so resolved records keep their acceptance
     identity. The SQL file-state report and node detail read the chunks.
     Records below the threshold keep their inline shape for every reader.
   - **Incomplete submissions.** See "As built in slice 3" under the
     incomplete flow.
   - **Tests.**
     - 400-path manifests and 300-path inventories fit the envelope, are
       stored once, replay, and reject tampered chunks.
     - The graph_qualification e2e tests cover two cases. A 200-file change is
       accepted, and it fails as the incident did when externalization is
       disabled. The f6a543f9 shape (step 1 fails review once, step 2 exits
       early once) completes with no rollback, and it is left `pending` when
       the incomplete path is disabled.
     - The kernel state machine now mixes in random early exits.
   - **Open: performance.** Large boundaries are slow at runtime: 200 files
     take about 48 s, and a 400-file revision cycle took 5 minutes. Not
     investigated.
4. **Budgets and escalation.**
   - the budget split
   - the escalation planner (depends on defect 1: registry-built inputs)
   - the directive, and the typed operator gate

   **Status (2026-12-01): implemented** on `claude/task-revision-loop` in three
   commits:
   - 4a: the crash budget split (f93bd89e6). See "Budgets".
   - 4b: the operator gate (ef53356f1).
   - 4c: the escalation planner. It avoids defect 1 by taking no inputs.

   See "Escalation" for 4b and 4c.

   **Defect 1 fixed (2026-12-02).** The controller creates a gap planner
   for a failed verification or a failed required check in a quiescent
   legacy graph. It bound the routine snapshot and the evidence but declared
   no `inputs`. At dispatch, `_resolve_bound_interaction_contract` refused it
   with "decision target does not declare its canonical routine snapshot
   input", and the run paused on a failed node. Both constructors in
   `graph/commands/schedule.py` now declare `routine_snapshot` and
   `verification_evidence`. The evidence schema is `VerificationReport` or
   `CheckResult`; it is left out for a failure record, which the gap planner
   contract's evidence port does not list.
   - Tests: kernel tests run a compiled legacy routine to both recovery
     planners and lease them. A graph_qualification e2e dispatches the
     planner through the real runtime to a scripted runner. Each fails on
     the old code, the kernel tests with defect 1's own error.
   - Not covered: decision-v1 (reliable-plan) runs. Their gap planners come
     from the decision macros, which already declare the inputs. A
     controller-created planner there would now fail differently, with
     "decision-v1 snapshot is bound to an unrecognized role/stage", because
     it has no `gap_planning` stage. No test reaches that path.
5. **Cleanup.** Retire controller gap-planner creation for unit regions, and
   update the presenter.

   **Status (2026-12-02): implemented** on `claude/task-revision-loop`.
   - **Gap planners.** Retiring them for unit regions landed in slice 1
     (`_current_failed_*_results` skip unit regions). Nothing more was needed.
   - **Presenter.** A unit region's task state misleads. It reads
     `needs_revision` while a later revision builds, which the summary showed
     as `failed`. It reads `pending` while the evaluators judge a submitted
     candidate. Node attempt counters restart with each revision, so the
     summary also showed "attempt 1".
     - `task_unit_progress_view` gives each unit a phase and its attempts. The
       phases are `pending`, `building`, `verifying`, `recovering` (escalation
       planner), `pending_user_action` (exhausted), `completed` and `failed`.
     - Past attempts read `revision_needed` or `incomplete`. The current
       attempt reads `passed` once closed, and `failed` once exhausted.
     - The snapshot stores the view as `decisions.task_units`.
       `GraphRunLifecycleService.task_unit_progress` reads it, and
       `graph_step_summaries` uses it for unit regions.
   - **What the run board shows.** Status is the phase, and "Attempt N of M"
     is the revision and its budget. The disposition reads `revising` from
     revision 2, or `escalating` or `exhausted`. Non-unit regions are
     unchanged.
   - **Tests.**
     - The view through a full cycle, an incomplete attempt, and escalation
       then exhaustion.
     - The presenter for unit and non-unit regions.
     - The API run response before and after an operator extend.
     - Removing the presenter override fails the presenter and API tests.
   - **Still open from the code map.** The I3 driver check and the
     `== "completed"` audit. Both were done next; see below.

   **The `"completed"` audit and the I3 check (2026-12-02).**
   `src/orchestrator` has 172 `"completed"` literals. None needed changing
   for phase 1. They fall into five groups:
   - **Planner-built graphs.** About 70 are in the reliable-plan modules
     (`reliable_plan_*`, the joined driver, the batch, correction and
     verification decisions, `work_result`). Those graphs have no units until
     phase 2.
   - **Not node states.** About 60 are run lifecycle, outbox, Codex turn,
     record or conflict-resolution statuses, or step summaries.
   - **Producers.** Callbacks, record commands, boundary finalization and the
     unit policy emit `completed`. The policy pass rewrites a unit member's
     completion to `submitted` at the `apply_command` choke point, so no
     producer changed.
   - **"Accepted" checks.** These rightly exclude `submitted`:
     - step-order state dependencies (`scheduler.py:168`, which holds the
       next step until the unit closes and fixes defect 2)
     - completion eligibility and final-invariant fulfillment
     - contract fulfillment for candidate-free regions
     - planner, gap-planner and plan-verifier states
   - **"Execution finished" checks.** Each was checked against a `submitted`
     member:
     - A late callback is already rejected as stale, because the node's lease
       is released first.
     - Run cancel and `record_decision` never touch unit members.
     - No edge in a compiled unit reaches a member from the retirement sweeps:
       a check has no `check_result` out-edges, and there are no failure
       branches.
     - Only planner patches and gap planners reach the patch validator's
       protected states and the gap-planner prompt's blocked list.
   - **Region task states.** Unit regions still derive legacy states:
     `needs_revision` while revising, and `pending` while evaluating. Run
     summaries read the unit instead (slice 5). Nothing else is misled:
     completion requires `accepted`, and controller recovery skips unit
     regions.
   - **For phase 2.** Once planner patches can reach unit regions, these must
     treat `submitted` like `completed`:
     - the retirement sweeps (`_retire_node_events`,
       `_downstream_retirable_node_ids`)
     - the patch validator's protected states (`RUNNING_STATES |
       {"completed"}`)
     - the gap-planner prompt's blocked list

   What changed:
   - **I3 check.** The kernel decides a unit in the command that completes
     it. An open unit whose members are all `submitted`, with no gate pending
     in its region, can only come from a defect. The projection snapshot
     lists these as `undecided_units`, and the blocked reason names them as
     `task_unit_undecided: <unit> (<worker> at revision N)`. The driver logs
     an error and pauses with that typed reason, which counts as a
     `system_fault`. Before, such a run paused as a generic "graph quiescent
     with non-terminal node(s)".
   - **Pause, not fail.** The plan said "fail loudly". A failed run cannot be
     resumed, and a run stopped by a kernel defect may be resumable after the
     fix, so the driver pauses under a typed reason instead.
   - **Pause kind.** `task_revision_exhausted` now counts as `awaiting_input`
     rather than `system_fault`, because the operator decides it.
   - **Tests.**
     - The invariant oracle asserts `undecided_units` is empty after every
       command, so every unit test and the Hypothesis state machine check it.
     - A kernel test simulates the defect and checks the reason, and that a
       pending gate in the region is not flagged.
     - A driver test seeds the defect and checks the typed pause.
     - Pause-kind tests.
     - Removing the gate exclusion or the driver mapping fails its test.

   **The planner-step guard (2026-12-02).** Until phase 2, nothing stopped
   `task_units: true` on a routine with a planner step. The compiled tasks
   would become units, the planner's tasks would not, and a planner patch
   could reach the three phase-2 paths above that treat only `completed` as
   finished. That mix had no tests. Now it is refused:
   - `compile_routine(..., task_units=True)` raises when the routine has a
     planner step. Reliable-plan runs are covered, because their planner is
     a planner step.
   - Run creation checks the same rule (`validate_graph_routine(...,
     task_units=...)`), so the API refuses the run with a 422 before it is
     stored. The driver's seed is the backstop: a stored run that breaks the
     rule pauses as `graph_routine_invalid`. The CLI cannot set
     `task_units: true`, because `--config` values are strings and run
     metadata accepts only a boolean.
   - Fan-out tasks are not refused. Their reader and join run once, before
     the worker, and add no nodes, so a revision does not touch them.
   - Tests: a compiler test and an API admission test. Each fails without
     the guard. Keep the guard until slice 8 qualifies the two-horizon path
     through replay and final acceptance.

The Phase 1 exit gate is end-to-end completion of the `f6a543f9` shape on a
compiled routine with a live model. The GardenGame follow-up met the gate with
saved builder checkpoints, a failed first review, and a passing second review.
[GardenGame completion evidence](#7-gardengame-live-completion-2026-12-03)

### Before phase 2 (2026-12-02)

Phase 1 merged on 2026-12-03. The qualification below covers the compiled
revision loop and motivates the remaining builder and verifier work.

**What the current tests prove, and what they don't.** The kernel, store,
driver and scripted e2e tests (about 50 on the unit path, all run in CI)
prove the machinery does what the design says. Every one of them uses scripted agents, so none shows that the change
improves real runs:
- that a real worker fixes the findings it is given
- that a real verifier settles on a verdict instead of finding new problems
  each time (D7)
- that attempt N+1 really starts from attempt N's files in a real worktree
- what revisions cost in tokens and time
- that default runs (units off) still behave after the merge

The following results cover the first Tier B runs and the successful
GardenGame follow-up.

#### 1. Fix defect 4 first

`{{context.*}}` placeholders are never rendered, and verifiers get no
`context_from` bindings. Five of the 20 fixed routines use them, including
quick-change (S-02 and S-03), the routine f6a543f9 ran. Their workers and
verifiers see the literal placeholder. A live comparison on those routines
would then measure prompts with missing context, not the revision loop.
Defect 4 was out of scope for the design; it is now a prerequisite for the
evidence.

**Done (2026-12-02).** It affects every run, with units or without.
- **What happens now.** At dispatch, the runtime reads each `context_from`
  file the task's text refers to, from the run's worktree
  ([graph_runtime/task_context.py](../../src/orchestrator/graph_runtime/task_context.py)).
  The prompt builder then substitutes the placeholders in the worker's
  `task_context`, the verifier's objective (the same text) and the
  escalation planner's task specification.
- **Both spellings.** `{{context.<as>}}` and `{{<as>}}`, as the legacy
  renderer did. Routines use both `as: intent` and `as: context.intent`
  with `{{context.intent}}`.
- **Kept from the legacy builder.** Section extraction, the per-source
  `max_tokens` limit (4 characters per token) and one shared budget. A cut
  ends with a note that names the file. The budget is 16,000 characters,
  half the legacy 8,000 tokens, so a verifier's objective and its packet
  still fit one prompt.
- **Not kept.** `summarize`: the summary cache it used was removed in
  September.
- **Missing files.** A referenced required source that is missing fails the
  node's dispatch, with an error that names the source and its path. A
  missing optional source renders as a short note. Sources the text never
  refers to are not read, so routines that list `context_from` without
  placeholders (event-source, module-consolidation-3) are unchanged.
- **Verifier prompt.** The context appears once, on the Objective line. The
  packet's copy of the objective points at it.
- **Which files.** The live worktree, not the node's base snapshot. Graph
  executions share one worktree and run one at a time, so it holds what the
  node starts from. If a worker edits a context file, its verifier sees the
  edited version.
- **Found only end to end.** The stored projection does not keep an edge's
  `purpose`, so the first version of the source lookup found nothing in a
  real run, while the unit tests passed on a freshly compiled graph. The
  lookup now identifies context-source nodes by their payload.
- **Tests.** 9 unit tests (lookup, file rules, worker, verifier and
  escalation prompts) and 2 graph-qualification e2e tests through real
  dispatch: a file written by step 1 reaches step 2's worker and verifier,
  and a missing required file stops step 2's worker before it runs. Each
  fails without its part of the fix.

#### 2. Tier A: a real Codex process with a scripted model (CI)

Extend the loopback pattern in
[tests/e2e/test_codex_cli_graph.py](../../tests/e2e/test_codex_cli_graph.py).
That test drives the installed Codex CLI through a real authenticated run
against a loopback model that issues one graph tool call. Tier A extends
the loopback model to a per-turn script: shell writes in the worktree, then
the submit tool. It needs no paid model. CI does not install the Codex CLI,
so these tests would skip there today, as the existing one does. Installing
Codex in the slow job makes tier A a CI gate.

Scenarios, each on a fixed routine with `task_units: true` unless stated:
- **A1, fail then fix.** The worker writes a file and the verifier fails it.
  Revision 2's prompt carries the finding, the file is on disk when revision 2
  starts, and the run completes. The next step starts only after the pass.
- **A2, incomplete exit.** The worker writes files and exits without
  submitting. Attempt 2 starts with those files present, and no check ran on
  attempt 1.
- **A3, large change.** The worker writes 400 files. The submission succeeds
  (defect 3), and the test records the staging time (see "Performance").
- **A4, exhaustion.** The verifier always fails. The escalation planner
  declines, the run pauses as `task_revision_exhausted`, an API extend grants
  an attempt, and the run then completes.
- **A5, crash mid-revision.** The Codex process is killed during revision 2.
  The crash retry starts from candidate 1's files, not the baseline.
- **A6, units off.** A1's routine without units: the controller's gap
  planner dispatches and leases (defect 1 through a real process).

What tier A adds: the real process boundary, real files and git snapshots,
the prompts Codex actually receives, and real manifest sizes.

**Done (2026-12-02): all six pass, run locally.**
[tests/e2e/test_codex_server_task_units.py](../../tests/e2e/test_codex_server_task_units.py)
took about 4.5 minutes at first and about 2.5 after the boundary fix below.

- **Runner.** These tests use `codex_server`, the runner graph runs use,
  not the CLI runner named above. The CLI runner submits on any clean exit,
  so A2 cannot happen there. With `codex_server`, a worker must call
  `submit`, as a live model must.
- **Scripted model.** The runner's LM Studio provider sends inference
  through the Orchestrator's bridge (`/api/agent-runners/lmstudio-codex`).
  The test points that bridge at a scripted model
  ([codex_server_loopback.py](../../tests/integration/codex_server_loopback.py)).
  Codex runs as a real `codex app-server` process. It executes the
  script's shell commands in the run's worktree and calls the real `submit`,
  `grade` and recovery tools. Only the model's replies are scripted.
- **How it runs.** The server runs with auth on. The fixture repository does
  not ignore `.orchestrator/`, and each test fails if the driver logs a
  worktree-isolation breach. Run them with `make test-codex-e2e`, which
  CI's `codex-e2e` job also runs.

| | What the real process showed |
|---|---|
| A1 | Revision 2's prompt carries the verifier's finding. Its first `cat` shows attempt 1's file on disk. Both verifiers read the candidate they grade. Step 2's worker starts only after step 1 passes. |
| A2 | Originally, the worker's unsubmitted draft opened revision 2, and the check ran on candidate 2. The checkpoint regression now expects continuation in revision 1 and one check on candidate 1. |
| A3 | 400 files: at first the submit was staged in about 25 s and the verifier started about 75 s after it (133 s in all). After the boundary fix, 2.4 s and 8 s (22 s in all). See "Performance". |
| A4 | Two failed revisions, then the escalation planner submits `pause`. The run pauses as `task_revision_exhausted`, which is emitted twice, at exhaustion and on the decline. An API `extend` resumes the run. The operator's guidance reaches attempt 3, which passes. |
| A5 | The `codex app-server` process is killed (SIGKILL) during revision 2. The crash retry is still "revision: attempt 2 of 3". It starts from candidate 1's files, and the killed attempt's partial file is gone. |
| A6 | Units off: the verifier's fail reaches the controller's gap planner through a real process (defect 1), and its patch is accepted. The scripted planner proposes no work, so the run fails with `recovery_planner_no_successor` instead of stalling. |

**Bugs found and fixed on the way:**
- **LM Studio traffic went to port 8000.** Graph dispatch never gave the
  runner the server's own address. So `codex_server` with the LM Studio
  provider sent model traffic to `localhost:8000`, whatever port the server
  was on. The address now travels in `ExecutionContext.orchestrator_base_url`.
  The field is never serialized or shown to the model, so prompts and
  prepared executions are unchanged.
- **Bridge target.** The bridge's LM Studio address can now be set through
  app state (`lmstudio_base_url`); the default is still `127.0.0.1:1234`.

**Found by tier A, fixed afterwards (2026-12-02):**
- **The bridge failed with auth on.** Codex sends no token to
  `/api/agent-runners/lmstudio-codex`, so an Orchestrator served with auth
  rejected it with 401. The bridge now has its own router outside the token
  check and admits only clients on this host, the runner processes the
  server starts. Remote clients are refused even with auth off.
- **The escalation planner was told it is a Builder.** Its prompt opened
  with the Builder system prompt ("implement the requirements…"). The
  Builder binding still picks its model profile, but its system prompt is
  dropped.
- **The leak check flagged the Orchestrator's own artifact store.** The
  project artifact store lives in the target repository's main checkout
  (`.orchestrator/artifacts`), so a repository that did not ignore
  `.orchestrator/` got a "worktree-isolation breach" error after every run.
  `dirty_paths` now excludes exactly the store and its locks.
- **Not a CI gate.** CI excluded all of `tests/e2e/` and did not install
  Codex. A fourth required job, `codex-e2e`, now installs Codex 0.172.0 and
  runs `make test-codex-e2e`. It has not yet run on a Linux runner, so its
  first run checks that Codex's Linux sandbox behaves as macOS's did here.

**Found, fixed on its own branch and merged here:** every `codex_server`
run offered the model the account's ChatGPT connected apps as tools (Gmail,
Google Drive, Google Calendar, Wallet and others), because the runner copies
`~/.codex/auth.json` and, unlike the CLI runner's preset, did not turn apps
off. Every app-server launch now passes `--disable apps`, in every
restrictions mode. A hermetic end-to-end test
([test_codex_server_connected_apps.py](../../tests/e2e/test_codex_server_connected_apps.py))
gives Codex a made-up login with one app and checks the model never sees it,
with a control run that does; `make test-codex-e2e` runs it.

#### 3. Tier B: live models on fixed routines (manual, paid)

A server from this branch on its own port and database, `codex_server`, and
GPT-5.3-Codex-Spark. Each run is judged by an acceptance command
that the verifier never sees, not by the verifier's own grade.
- **B1, replay f6a543f9.** Use `quick-change` on the GardenGame leaf-food
  request with units on. The target is a completed run. Record a typed
  operator gate as a diagnostic outcome.
- **B2, A/B comparison.** A small task set on fixed routines, each task run
  with units off and on, at the same commit with the same model. Include
  tasks with a strict rubric so that first attempts fail. Per run, record:
  - correct by the acceptance command
  - revisions used, and whether escalation or the operator was needed
  - step-order violations: a downstream worker leased while an upstream task
    had not passed (read from the events)
  - tokens and wall time
  - verifier findings that cite no spec or rubric item (D7 drift)
- **B3, default-run regression.** The same routine with units off, on main
  and on this branch. This confirms that defects 1 and 3 and the oversight
  `file_state` port change nothing else in default runs.

Store each result as a comparison artifact, as the reliable-plan dogfood
evaluation does ([dogfood-reliable-plan-evaluation.md](../dynamic-graph/dogfood-reliable-plan-evaluation.md)),
and add the unit fields (revisions, phase, escalation) to
[scripts/compare_carriers.py](../../scripts/compare_carriers.py).

**Proposed Tier B pass bar used in the comparison:**
- Units on: no run ends in an untyped pause or a failed node. Every run that
  does not complete stops at the typed operator gate.
- Correctness with units on is at least the units-off result on every task,
  and better on the tasks whose first attempt fails.
- Zero step-order violations with units on.
- B1 completes.
- Cost is reported against units off. Peter sets the acceptable ratio.

**Tier B results (run 2026-12-02 and 2026-12-03).**
- **Setup:**
  - Every run used gpt-6.1-terra at high reasoning, the settings f6a543f9 used.
  - Spark is no longer offered, so the plan's model could not be used.
  - Each server was isolated, with its own port, database, repositories and
    worktrees.
  - Clarification questions got the agreed reply, "Proceed with your best
    reading of the request."
  - Tasks, hidden tests, harness and per-run scores are in
    [tier-b-2026-12-02/](tier-b-2026-12-02/).

**Two bugs stopped the first runs.** Both are fixed on this branch, and main
has both.
- **Every real implementation step crashed** (b1d39913e). A five-file, 8 KB
  change made a 36–56 KB `file_state_accepted` event, over the 32 KiB
  limit, which was recorded as `runner_died` until the crash budget ran out.
  The store copied each file-state record's whole body, candidate
  inspection included, into its nested `payload`. It now stores a
  descriptor instead. Paths also move out by whole-record size, and the
  inspection's encoded size is bounded. Tier A had not caught this because
  its scripted changes were tiny.
- **A verifier graded by requirement record id** (c36c849b9), as in
  `requirement-s-02-t-01-r1`. The kernel refused it as a stale binding that
  can't be corrected, and the node failed with no retry. Such an id is now
  translated to the requirement's own id.

The six runs those bugs broke are listed as superseded in `results.json`.
The table below is from runs on the fixed code.

| Task | Units | Outcome | Hidden tests | Revisions | Input tokens |
|---|---|---|---|---|---|
| slugify | on | completed | 24/24 | 0 | 504k |
| slugify | off | completed | 24/24 | 0 | 484k |
| durations | on | completed | 40/40 | 0 | 571k |
| durations | off | **failed**, `recovery_planner_no_successor` | 40/40 | – | 773k |
| semver-ranges | on | completed | 39/39 | 1 | 958k |
| semver-ranges | off | **failed**, `recovery_planner_no_successor` | 39/39 | – | 839k |
| B3 durations on main | off | **paused on a failed node** | 40/40 | – | 491k |
| B1 fallen-leaf-food | on | operator gate after 5/5 | game: 745/745, build ok | 4 + 1 in S-02 | 4.75M |

- **B2: units turn verifier failures into finished runs.**
  - Every arm produced correct code by the hidden tests.
  - The difference is what a failed verification does. In three of the six
    B2 runs the implementation verifier failed correct code, and units
    decided the outcome:
    - **semver, units on:** revised once and completed.
    - **semver and durations, units off:** the controller's gap planner (now
      able to start, thanks to defect 1) classified the failure as
      `no_gap`. The run then failed, though its code was correct.
  - Units on: 3 of 3 completed. Units off: 1 of 3.
  - Cost is about equal: 2.03M input tokens with units, 2.10M without.
- **B3: the branch removes main's failures in default runs.** Main's
  durations run showed three of f6a543f9's defects live:
  - Its S-02 verifier saw an unrendered `{{context.intent}}` and failed the
    criteria (defect 4).
  - S-03 started anyway, a step-order violation (defect 2).
  - The controller's gap planner could not start, a failed-node pause
    (defect 1).

  The same task with units off on this branch rendered the context, had no
  step-order violation, and ended in a typed failure rather than a
  failed-node pause. No other difference was found.
- **B1:** S-02 passed on its second revision. S-03 used its whole revision
  budget and entered `task_revision_exhausted`. See the journal trace below.
- **Step order:** zero violations with units on.
- **Clarifications:** nine questions, all about real gaps in the B2 specs
  (sub-microsecond rounding, malformed ranges). Every durations and semver
  run asked; no slugify run did.

**Against the proposed bar:**

| Bar item | Result |
|---|---|
| No untyped pause or failed node with units on | met |
| Correctness on ≥ off | met: equal by hidden tests; run outcomes better with units on both first-fail tasks |
| Zero step-order violations with units on | met |
| B1 completes | Met in the follow-up. The initial B1 run reached the operator gate. |
| Cost | about equal on B2; B1's 4.75M is dominated by its 76 MB worktree context |

**What tier B adds to the open work:**
- **Verifier evidence and scope (D7).** Three B2 S-03 runs passed hidden
  tests and failed verification on inputs longer than 4,300 digits. Keep
  verifying findings against the requested behavior and rubric. In B1, the
  verifier misread the code it had opened. Require evidence from the active
  code and test contents, and report missing checks as unverified criteria.
- **Escalation planners cannot see progress.** The brief for an incomplete
  exit only says "ended without submitting". It should carry the worker's
  final report and what changed since the previous candidate.
- **Workers hand back "not ready" on purpose** when the Builder prompt
  forbids submitting with a requirement blocked. Each hand-back currently
  spends a revision. The follow-up below gives builder work and independent
  reviews separate counters.
- **The grade-id rejection is classified wrong.** An unrepresented
  requirement in a verification is labelled a stale binding with no
  correction allowed. The translation in c36c849b9 covers the case seen
  live, but other id slips still fail the node.

#### 4. Known gaps to close or accept explicitly

- **Performance — fixed.** A3's event log (400 files, one attempt, about
  130 s in all) showed five steps of 22–26 s each: the worker's staging and
  close, and the verifier's baseline, staging and close. The verifier
  changed nothing and still spent about 70 s. Each runner boundary
  fingerprinted every changed path with two git processes (`ls-tree` and
  `cat-file`), about 15 s per boundary for 400 paths. It now reads them all
  with one `ls-tree` per batch and one `cat-file --batch`
  (`snapshot_paths_metadata`); the fingerprints are identical. A3 now takes
  22 s, and graph qualification about 6.5 minutes instead of 9. B2 still
  reports cost per revision.
- **Worker contest channel (D7 follow-up).** A worker cannot yet dispute a
  finding. Tier B counted the drift: three of the six B2 implementation
  verifiers failed correct code on out-of-spec inputs, and B1's last
  verdict included incorrect claims about the submitted files. Tighten evidence
  grounding and consider a channel for builders to challenge specific findings.
- **Decision-v1 controller recovery — fixed.** A controller-created gap
  planner in a reliable-plan run failed at dispatch with "decision-v1
  snapshot is bound to an unrecognized role/stage". It now gets the
  `gap_planning` stage and the `decision` and `classified_gap` outputs that
  macro-built gap planners declare, and is answered as a correction
  decision; a test lets the controller create one in a sealed reliable-plan
  run and renders its decision packet. Separately, a routine that sets
  decision-v1 but has fixed tasks could never dispatch them; run admission
  now refuses it.
- **State machine outcomes — added.** The Hypothesis machine now also crashes
  leased nodes through the runtime's protocol (baseline, `runner_died`,
  restore) with or without a 400-path partial change, and delivers 400-path
  worker changes. It checks that a crash keeps the revision and the base
  snapshot, and that large changes are chunked. About half of its 50
  examples crash a node during a revision.
- **CI's slow job fails on main.** Running it for defect 4 found 19
  failures. 18 fail on main too: CLI, worktree, server supervisor, outbox,
  journal, recovery-successor, submission-gate and sequential product-path
  tests, three routine-compile tests (one names `routines/per-model-yaml`,
  which has duplicate step ids) and the graph public-exports list. The 19th was this branch's: slice 4b's resolution
  route was missing from the graph API route allow list, now fixed. On
  2026-12-02, after the tier A fixes, the slow job fails the same 18 and
  nothing else. A separate session is fixing them on main. Tier A runs in
  its own `codex-e2e` job, not this one.

#### 5. GardenGame replay journal trace

The original run `f6a543f9` paused as `graph_blocked` on a failed recovery
planner. The `task_revision_exhausted` result belongs to B1, run `47ae5322`.
The following positions are run-local graph event positions from B1.

| S-03 event | Evidence | Effect |
|---|---|---|
| Revisions 1–3 | The worker saved leaf geometry, added the falling transition, and fixed the motion harness. Each turn ended before submission. | The runtime staged three incomplete candidates. The first two reopened at positions 457 and 495. The third exhausted 3/3 at 533 before any S-03 review. |
| Escalation and extension | The planner treated the three exits as the same failure. It returned `pause` at 554. The operator extended the budget by two at 565. | S-03 reopened on the saved revision 3 snapshot. |
| Revision 4 | The worker reported 745 passing tests, passing motion checks, and a successful build. Browser, keyboard and accessibility inspection remained blocked. `npm start` had hit an occupied port. | Its fourth incomplete candidate consumed another revision and reopened at 622. |
| Revision 5 | The worker submitted `candidate-s-03-t-01-5` at 650. Both automated checks were file-existence checks for task documents. The verifier returned F on R1 and R3 at 701. | The verdict was S-03's first and exhausted 5/5 at 708. The one escalation had already run, so the driver paused at 712. |

The verifier's lease and verdict cite the same file-state record for commit
`bccd85452524e5bee02ac1c77beeb72eab382460`. Its log shows it opened that
commit and read the first 80 lines of `paper-food.js`, then searched for
seed-related terms and test filenames. The commit contains unused `bowl` and
`seed` helpers, plus the leaf renderer, falling cut-cell geometry, and focused
tests inside `tests/paper-food.test.cjs`. The claim that the feature and tests
were absent was incorrect. The browser-dependent requirements still lacked
evidence. The paused worktree retains the edits and the candidate snapshot is
available in Git.

#### 6. Builder checkpoint follow-up (2026-12-03)

- **Default.** Use units for new fixed routines. Enable them by default for
  planner-built work when that topology is supported and qualified.
- **Builder cycles and review revisions.** A clean hand-back or a local repair
  happens inside the current build revision. Record builder continuations
  separately and bound automatic continuation when progress stalls. An outer
  revision follows a submitted candidate rejected by the verifier or a required
  check. Keep the crash-retry budget separate. Pass still closes the unit only
  after all required evaluations settle.
- **Pause and resume.** When the builder is genuinely blocked, finish the
  execution boundary and preserve its checkpoint in the run's branch/worktree.
  Expose the blocker and resume from that checkpoint in the same review
  revision once it is resolved. A builder checkpoint is internal work state.
  Evaluators and downstream steps receive only a submitted candidate.
  The product-path cases cover a clarification request and an operator pausing
  an active builder. Both resume with the saved files available.
- **Operator authority.** The sealed reliable-plan path requires the existing
  independent passing evidence. No new human acceptance override is needed.

The compiled-path test submits only one candidate after two builder hand-backs
in revision 1. The previous step's failed verdict still advances its own
review revision. A separate check pauses on an unchanged worktree, fences a
sibling writer and resumes the saved build. A rejected pre-submit check can
also be repaired from a checkpoint in revision 1. The rejected-answer receipt
replay applies to decision submissions, which produce those receipts.
Projection checkpoint schema 35 retains the new builder history. Review prompts
ask the verifier to inspect active code and test contents, and to report
unavailable validation as missing evidence.

#### 7. GardenGame live completion (2026-12-03)

Run `23e38c4e-ff5f-4153-8e4e-6c63dac0076a` completed at 18:39 EST
(23:39 UTC). The isolated `quick-change` evaluation used task units and
GPT-6.1 Terra at high reasoning. It imported the current GardenGame files into
the run worktree before editing and added a required check for the browser
receipt, game tests, and build. The operator supplied browser observations
through the normal clarification flow. [Run launch record](../../.orchestrator/evaluations/garden-leaf-live-20261203/results/runs.jsonl)

- All three task units closed. S-03 saved four builder checkpoints during
  review revision 1 and one during revision 2. The first submitted candidate
  failed review at graph position 529. It needed evidence of the initial
  baseline copy and dry run, and a live reduced-motion browser check. That
  verdict opened revision 2 at position 536. The second review used the
  archived command activity and the builder's contemporaneous report that
  the dry run showed no differences.
- `candidate-s-03-t-01-2` passed the required check at position 634 and earned
  three A grades at 671. The check verified the browser receipt against the
  submitted game files, reran all 770 game tests, and built 39 gardens. The
  browser evidence covers the leaf rendering, harvest, keyboard controls,
  accessibility, undo, restart, and reduced motion.
  [Browser evidence](../../.orchestrator/evaluations/garden-leaf-live-20261203/worktrees/r1/docs/fallen-leaf-food/browser-evidence.md)
- S-03 closed at position 678 and the run reached `completed` at 687. The run
  branch `orchestrator/run-23e38c4e-ff5f-4153-8e4e-6c63dac0076a` finalized at
  `7561f64df6f40776a4bc26b7e40dc8c86d166617` with the accepted Git tree
  `e514642bbc34af4f4ed678fdea2504904c785ce6`.

### Phase 2: planner-built graphs

6. **Units from patches.** Declare a unit atomically with the accepted patch
   that creates its worker and candidate-bound evaluators. Use that membership
   for both reliable-plan decisions and horizon templates. The last batch
   currently shares a region with the workflow-wide acceptance check and
   audit. Keep those obligations at run scope. Reject patches that add or
   retire executables within an existing unit, and protect submitted members
   from rewiring while their outcome is pending.

   **Implementation and evidence (2026-12-03).** Reliable-plan decisions and
   horizon-template patches now use the same patch-acceptance boundary to
   declare the worker and its candidate-bound verifier and checks. The saved
   routine snapshot carries the mode; older snapshots with existing units
   retain it on replay, and legacy runs without units keep the old path. The
   declaration and the accepted patch are persisted together. Final acceptance,
   final audit, and final invariant checks stay at run scope, including in the
   final batch. Candidate bindings must be compatible with the worker and
   future revisions; executable additions or retirements within an existing
   unit and pending-member rewiring are rejected.

   The real decision finalization boundary covers both unit and legacy modes.
   SQLite controller tests accept and replay both planner paths, verify sealed
   worker and verifier assignments, and show that a rejected mixed patch leaves
   the graph intact. A kernel run closes a unit while the run-wide final check
   is still pending. The expanded focused suite passed 566 tests, including 63
   planner-unit cases. Graph qualification passed all 8 serial projection
   timing cases and 620 other cases with local loopback access. Ruff, Pyright,
   and the graph projection boundary check also passed. The public planner-step
   admission guard remains in place. The saved unit-mode field changes the
   projection checkpoint shape; schema 36 invalidates older disposable caches
   so they rebuild from events.

7. **In-place revision.** Route a unit's failed evaluation to the unit policy,
   including where horizon templates currently build a failure-triggered gap
   planner. Retain corrective regions for non-unit failures, including plan
   correction and final audit. Carry the builder checkpoint and pause contract
   into the planner-built worker path while preserving the sealed assignments
   and independent verification.

   **Implementation and evidence.** Planner-built units wait for every
   candidate-bound evaluator before reopening the same worker and evaluators
   on the prior candidate snapshot. Evaluator bindings are refreshed, including
   check results consumed by a verifier. Unit failures no longer feed a gap
   planner; mixed and wildcard edges retain recovery for non-unit failures,
   including run-wide final checks and audits. Submitted unit members cannot
   be rewired through a wildcard edge.

   Command and replay tests cover reliable-plan and horizon patches, failed
   checks and verifiers, sibling settlement, mixed failure selectors, late
   edges, and final audit recovery. Real runner-factory assertions preserve
   distinct sealed worker and verifier assignments on both revisions. Runtime
   tests cover builder checkpoints, clarification, operator pause and resume,
   and local repair without creating a premature candidate. A staging
   regression also covers a small changed-file manifest combined with large
   validation evidence: the manifest is stored separately when the complete
   event approaches the size limit, while replay retains all evidence.
   A linked-worktree commit exposed hook Git variables reaching a
   module-scoped repository fixture. Test setup now clears those variables at
   session scope; a subprocess regression reproduces the hook environment.

   The focused planner and boundary suite passed, as did 1,091 projection
   closure cases, Ruff, Pyright, and the projection-boundary check. Host graph
   qualification passed all 8 serial performance cases and 648 other cases.
   The Task World submission gate passed 7,197 tests with 6 skips, and an
   independent Codex Server verifier gave all three requirements A grades.
   Successor release, accepted-evidence backfill and two-horizon qualification
   remain slice 8 work; the public planner-step guard stays in place until that
   qualification passes.

8. **Release accepted evidence.** Gate successor planning, downstream work and
   final acceptance on closure of the relevant units. Backfill bindings from
   each unit's accepted candidate and the exact results for it. Test a patch
   arriving during a revision and a passing verdict followed by a required
   check failure. In both cases successor work must wait for the unit to close.
   Qualify the two-horizon path through replay and final acceptance before
   lifting the planner-step guard.

   **Implemented:** External bindings are deferred until closure and backfilled
   with accepted candidate evidence; scheduler readiness gates relevant units
   while retaining non-unit recovery. Two-horizon reliable-plan integration
   cases passed in unit and legacy modes, including revision, successor work,
   final acceptance, audit, assignments and replay. The public planner-step
   guard was lifted and new runs default to units, with explicit false retaining
   legacy mode. The focused suite passed 118 tests; Ruff, Pyright and the graph
   projection boundary checker passed. Frozen evaluation cases explicitly retain
   legacy mode to preserve their sealed configuration. The final graph
   qualification initially encountered a nested sandbox permission failure in
   this environment. The normal submission quality gate and independent
   verification remain outstanding.
   Run-wide final obligations now wait even without explicit unit edges, including
   exhausted units; bound non-unit recovery remains dispatchable for mixed
   selectors. The continuation focused suite passed 46 tests; Ruff, Pyright and
   the projection boundary checker passed again. On the exact candidate, host
   `make test-graph-qualification` passed all 8 serial timing cases and 668
   other cases, including the nested sandbox test; 105 focused tests, Ruff,
   format, Pyright and the projection boundary checker also passed. The host
   evidence and hash manifest are recorded in the slice plan. No projection
   shape or reducer changed, and no paid model evaluation was launched.
   The revised candidate adds required-check failure and revision-time patch
   coverage through successor dispatch, final acceptance and replay, including
   candidate, evaluator, snapshot and sealed assignment identities. Host graph
   qualification passed 8 serial timing cases and 669 other cases on that
   candidate; the four focused cases, Ruff, formatting, Pyright and the
   projection boundary checker also passed. The first candidate's normal
   submission gate passed 7,219 tests with 6 skips; the revised candidate's
   submission gate and independent verification remain pending.

Each slice lands with its e2e tests in the required CI workflow.

## Tests

- **Invariant oracle:** I1–I7 checked after every kernel command in the
  existing kernel test suites.
- **Hypothesis `RuleBasedStateMachine`** over every shipped routine. For each
  lease, the scripted outcome is one of `pass`, `fail_grade`, `fail_check`,
  `incomplete`, `crash` or `oversized_change`. Liveness: the run completes or
  reaches a typed gate within a bounded number of steps.
- **e2e tests, required in CI:**
  - Fail once, then pass. The next step starts only after the pass, and the
    worker's attempt 2 base is candidate 1.
  - Checkpoint, then submit. Partial files are present when the builder resumes
    and the first candidate to reach review is still revision 1.
  - Exhaust, escalation directive, pass.
  - Exhaust, then the operator gate opens with its typed reason.
  - The f6a543f9 shape: S-02 verifier fails and the S-03 worker exits
    incomplete. The run completes.
- **Verifier scope (D7):**
  - Scripted previous findings, one of which cites no spec or rubric item.
    The N+1 verdict drops it and does not fail on it.
  - A prompt-builder test asserts that the skepticism framing and the spec
    are present in both revision packets.
- **Phase 2:** the state machine gains patch-emitting planner steps. The
  oracle runs I1–I7 on graphs that grow. One e2e test covers a reliable-plan
  run whose planner-built unit fails once and then passes, with no
  `corrective_work_region` created.
- **Rewrite** `test_graph_runner_verifier_fail_needs_revision` to assert the
  outcome instead of a region-id string.

## Decisions

All decided by Peter. D1 was decided on 2026-11-29 and D2–D7 on 2026-11-30.

| ID | Question | Decision |
|---|---|---|
| D1 | Name of the delivered-but-undecided state | `submitted`. `awaiting_verdict` was too specific and `awaiting_child` was not preferred. |
| D2 | Wait for every evaluator on candidate N, or fail fast on the first failure (revoking in-flight siblings) | **Wait for all.** One revision per candidate, with complete feedback. The worker's write claim already waits for the evaluators' read leases. |
| D3 | Escalation: planner directive first, or straight to the operator | **Planner first, then the operator.** |
| D4 | Should unfinished builder work run evaluation checks for feedback? | **No.** Checkpoint it in the current review revision and use the builder's own report. |
| D5 | Budget defaults | **3 review revisions** (from `retry.max_attempts`), **3 crash retries** per node per revision, and an escalation extension of **at most 2**, once. Builder hand-backs have their own count. |
| D6 | Scope | **Compiled and planner-built graphs.** Peter's note: B is much harder, but it is the reason for this variant, because fixed graphs already build and execute with much less difficulty. Head for B, but get compiled routines working first, then build up how the graph can grow. See Slices: phase 1 then phase 2. |
| D7 | Does the verifier on N+1 see N's findings, or get legacy fresh context only? | **Show the findings, with a full-rubric grade.** Peter's note: the prompt must encourage suitable skepticism toward previous findings, to avoid functionality creep where an attempt fails on a requirement that was never part of the original requirements. See Prompts. |

## Out of Scope

- Defect 4 (`{{context.*}}` rendering, verifier `context_from`). It is related,
  because verifiers grade intent, but it is independent. Fixed 2026-12-02 as a
  prerequisite for the evidence; see "Before phase 2".
- Infrastructure node failure beyond the crash budget becoming a typed gate
  instead of a paused run. Same principle; follow-up.
