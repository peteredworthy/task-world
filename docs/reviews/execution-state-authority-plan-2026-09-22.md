# Execution state authority: implementation plan for Luna

Status: proposed; implementation has not started. Prepared 22 September 2026.

## Objective

Make the existing graph command kernel and event-backed projection govern the
permissions, obligations, deadlines, and outcomes of managed graph executions.
Keep run, node, lease, and execution-attempt states in their existing owners.
Remove runtime decisions that independently reinterpret those states.

The motivating incident is a reliable-plan planner whose plain submit was
durably staged while its Codex turn remained open. The target includes adjacent
submission, callback, cancellation, recovery, retry, and run-status boundaries.
Completion means the joined runtime enforces the contract under failures and
restart, with obsolete alternative decision paths removed.

This plan authorizes no live experiment. Implement and validate using disposable
repositories, SQLite databases, subprocesses, and scripted transports. Starting
the live server, changing a live run, or executing a paid model needs separate
user authorization. Preserve runner selection and routine semantics.

## Read first and work in small slices

Read the current repository `AGENTS.md`, the managed graph submission section of
`docs/ARCHITECTURE.md`, and this plan. The decision-runtime architecture and
contracts in `docs/intent/31-decision-runtime/` constrain decision-v1 behavior.
The September 22 architecture follow-up ledger records completed work; do not
reimplement its historical defects merely because an older review lists them.

Use the assigned implementation worktree. If handed this plan in the main
checkout, arrange an isolated worktree through the permitted project workflow
before implementation; do not run git mutations in the main checkout. Preserve
unrelated edits. Use `uv run` for Python. Follow the current public module
boundaries, immutable projection rules, API validation, and signal queue rules.
Do not edit the live database or add database migrations. ORM changes, if any,
must work against fresh temporary databases without deleting existing data.

Implement one slice at a time. Each slice must have a passing focused regression
before proceeding. If a slice needs several changes to stay correct, keep them
together rather than shipping a partially wired policy. Use a small agent for
bounded searches or test mapping; keep an independent review for the completed
behavior. Do not launch paid runner probes as a substitute for deterministic
tests. At a context boundary, update the ledger at the end of this file.

## Evidence and qualifications

The current source contains these relevant owners:

| Concern | Existing implementation |
|---|---|
| Run lifecycle and node scheduling | `graph/commands/lifecycle.py`, `commands/schedule.py`, `commands/records.py` |
| Attempt states and submission/recovery transitions | `graph/projection_models.py:ExecutionAttemptValue`, `graph/commands/boundary.py` |
| Runner-facing submission | `graph_runtime/general_submission.py`, `decision_submission.py`, `dispatch.py:_AgentExecutionSession` |
| Completion and restoration | `graph_runtime/completion.py`, `runner_recovery.py` |
| Durable effect delivery | `graph_runtime/controller.py`, `outbox.py` |
| Runner ownership and transport | `graph_runtime/process_ownership.py`, `dispatch.py`, `runners/agents/` |
| Signals, liveness and quiescence | `workflow/signals/consumer.py`, `workflow/graph_driver.py` |
| Operator readback | `api/routers/graph.py`, graph runtime readers and maintained projections |

Source review and isolated reproductions found conflicting non-decision
resubmissions returning the original acknowledgement and premature planner
submissions bypassing structured rejection accounting. Source review found
plain submissions outside the terminal-close policy and graph-patch callback
admission without execution/lease fencing. Ordinary output callbacks already
have identity validation; audit each mutation ingress separately. The nested
runner cancellation risk still needs a
joined process-level reproduction; a standalone asyncio example is insufficient
proof that all production cancellation paths fail.

Correction to the initial audit: the wider system already has an independent
staged-submission watchdog. `SignalConsumer.reconcile_graph_liveness_once()` and
`_observe_graph_runtime()` implement a default 300-second deadline, missing-process
and expired-lease detection, durable reconciliation evidence, and quiescence.
The Codex adapter separately has a 180-second terminal-stop deadline. Trace why
the existing supervisor did not resolve the reported incident if bounded local
evidence is available. Do not assume that the run can remain stuck indefinitely
in every deployment, or create another watchdog.

The initial focused coordinator/Codex transport tests passed (51 passed, one
deselected). That is a baseline, not acceptance of the proposed behavior.

Source-versioning follow-up: replace receipt identity derived from a bounded
working-tree diff with Git-owned source versions. Record a stable Git commit or
tree identity for the orchestrator files used by an execution, and define how
dirty or untracked source is versioned before claiming exact replay. Keep
replay refusal when the source version cannot be proved. The source-boundary
limit is temporarily 4 MiB to admit the current architecture refactor; raising
it is not the long-term versioning design.

## Ownership decisions

| Fact | Intended authority and treatment |
|---|---|
| Applied graph run state | Existing graph lifecycle commands and projection. Workflow run status remains the existing signal-consumer-controlled product mirror; document its mapping and pending-intent semantics. |
| Pause, resume, cancel, clarification and approval intent | Existing signal/pending-action records. Preserve their owners; feed their consequences into graph commands. |
| Node eligibility, dependencies and completion | Existing graph scheduling and completion rules. |
| Active execution identity and resource claims | Existing lease plus execution attempt. A retry gets a new execution identity/generation; historical identity never regains authority. |
| Submission state, canonical payload, rejection allowance, retry disposition | Existing attempt and canonical events; expand these owners only where a fact is missing. |
| Required shutdown, deadlines and termination evidence | Typed facts associated with the existing attempt and effect events. Do not add a separate session lifecycle aggregate. |
| Delivery attempts and backoff | Existing outbox. Delivery success alone never proves domain completion. |
| Process tasks, locks, open sockets, parser buffers, MCP mounts | Ephemeral runtime ownership. Keep them local and injected; they cannot grant domain authority. |
| Health observations | Evidence about an exact process or transport. Repeated healthy observations are not work progress. |
| UI status and supervision caches | Derived read models. Rebuildable from canonical facts; never independent permission checks. |
| Draft grades and incomplete answers | May remain session-local until submitted. They must pass admission and validation, and be frozen into the canonical submission. Persist only if the existing resume contract requires it. |
| Token telemetry and output text | Existing telemetry/evidence mechanisms. Do not make each output line a state transition. |

Bring facts under the kernel when they determine whether an action is legal,
whether an obligation remains outstanding, or what recovery may do after a
restart. Keep physical execution and transient caches outside it. Preserve the
existing distinction between graph-mode and legacy workflows; do not migrate
the legacy engine or silently convert custom routines to decision-v1.

## Required invariants

1. Every agent-authored mutation validates the run, proposer, execution, lease,
   generation, and applicable attempt state against current canonical state.
   Pre-baseline dispatch uses its existing lease authority. Human/operator
   repairs use a separate explicit actor path and retain existing permissions.
2. While the attempt is open, invalid agent input yields a typed correction
   response and consumes the applicable durable allowance exactly once.
   Infrastructure failure is not charged as an invalid answer.
3. `submission_staged` freezes authored content and revokes further work
   mutations. Exact retries return the existing receipt; different content
   returns a conflict. The acknowledgement remains `durably_staged`, never
   synchronous `finalized_accepted`. Reads, telemetry and process observations
   remain legal; controller-only witness, finalization and recovery operations
   retain their state-specific permissions.
4. Staging establishes a bounded controller-owned completion obligation in the
   same transaction. Successful plain, advisory and decision submissions all
   have an explicit completion contract. No further model action is required.
5. Stop requested, stop message sent, turn completed and process quiescent are
   different facts. A timeout, generic cancellation or dead PID does not by
   itself authorize successful finalization.
6. Recovery may withdraw authority and record intent promptly. Physical capture,
   restoration, cleanup and workspace handoff require the necessary exclusive
   ownership and proof that the previous writer cannot continue.
7. Restart and duplicate effect delivery preserve payload identity, outstanding
   obligations, deadline anchors and retry limits. An in-memory flag cannot
   reset them or authorize a missing witness.
8. Lease renewal proves ownership/liveness only. It cannot extend a staged
   completion deadline or reset a semantic retry budget.
9. Run pause/cancel/final completion reports an applied terminal outcome only
   after the existing quiescence and completion conditions are satisfied.
   Failure to stop an owned writer leaves an explicit blocked/stopping outcome.
10. All paths use the same pure permission and consequence rules. Adapters may
    translate protocol details, but cannot redefine domain success.

## Design contract to freeze in slice 01

Retain the six existing attempt states unless a missing transition cannot be
represented accurately by typed evidence on the attempt. Prefer queries derived
from those states over booleans such as `submitted_callback` or
`terminal_typed_submission_accepted`. Do not create an independently mutable
`ExecutionSessionState`, a new workflow engine, or a generic state-machine DSL.

Write a permission matrix covering run states, active/stale lease authority,
attempt states, and operation classes: submit/retry, patch, grade, clarification,
health observation, stop observation, recovery, finalization and human repair.
Test the meaningful combinations; avoid multiplying all enum values blindly.

Use the existing controller transaction and outbox to persist consequences.
When staging requires more than snapshot publication, emit a separate typed
effect-intent event in that transaction or extend the existing mapping safely.
Do not replace snapshot publication or create an untracked background action.
Use one durable request identity for idempotent stop delivery. The runtime may
execute the committed effect immediately, but replay must discover the same
outstanding obligation.

Do not await finalization inside `submit`, or route runner stop behind an outbox
operation waiting on the worktree lock held by that same runner. Deliver the
acknowledgement and issue bounded stop without a circular wait. The existing
supervisor provides reconciliation, using the same canonical obligation.

Keep an orderly-close deadline and a later recovery deadline only if they have
distinct purposes. Preserve the existing 300-second staged watchdog policy.
Codex's current 180-second stop timeout is adapter-local and starts after sending
interrupt; it is not already a durable cross-runner contract. In slice 01,
explicitly decide its durable anchor and compatibility treatment, including
which supported adapters need an orderly-close deadline. Record those choices
in the canonical policy before wiring effects. Never renew a canonical deadline
on heartbeat or retry, and preserve its interpretation after restart.
Inventory existing pre-submit execution/tool timeouts. Preserve supported limits
and make their policy explicit. Where there is no bound, add a validated,
configurable execution budget with its chosen finite default documented in
slice 01; do not use token silence alone to kill a legitimate long-running tool.
Keep long-tool limits, execution budget and human waiting states distinct.

Historical events must replay without inventing successful completion or process
quiescence. Derive old staging deadlines from existing event timestamps and the
documented compatibility policy. Missing required evidence leads to existing
recovery/blocker behavior. Any projection shape change requires the repository's
checkpoint schema/version treatment; checkpoints are disposable, events are not.

## Implementation sequence

### 01 — Reproduce and freeze the ownership contract

Read the owners listed above and relevant tests before modifying production code.
Record which audit claims reproduce and which existing mechanisms already cover
them. Produce the permission matrix, transition/effect table, timeout policy and
field inventory. For each session flag, assign: derive from projection, retain
as ephemeral mechanism, or replace with a missing canonical fact.

Add focused failing regressions for plain-submit closure, conflicting resubmit,
premature-submit accounting, post-stage/stale patch, and nested cancellation.
Reuse real injected collaborators. Capture the incident sequence deterministically;
do not require the original run or a model connection. If a claim does not
reproduce, preserve the protection with a passing test and revise this plan's
ledger instead of weakening it.

Acceptance: the intended authority and remaining design choices are explicit.
Each reproduced failure reaches the faulty behavior rather than failing fixture
construction. Changes after this slice must reference an invariant above.

### 02 — Define pure execution permissions and missing durable facts

Extend the existing graph boundary command owner and public graph queries with
one shared admission policy and a typed allowed/rejected result. Keep it pure:
pass projection, actor/identity, operation and injected time; perform no I/O.
Add only the required attempt facts, typed command/event payloads and reducers.
Use the existing canonical event registry and immutable grouped projection.

Wire existing boundaries to the shared rules as the model is introduced. Avoid
dead framework code. Preserve existing identity, artifact integrity, candidate
validation and planner topology checks.

Acceptance: permission matrix, duplicate events, every-split replay, immutability,
checkpoint decode and historical events pass. New public queries do not expose
physical projection storage across module boundaries.

### 03 — Fence all agent mutation entry points

Apply the shared policy to graph patches/macros, submission, grades and
clarification. Derive the full execution identity from the trusted per-execution
callback binding, not model-supplied IDs. Enforce authority at the controller
transaction boundary as well as at ingress; a successful precheck can become
stale during an await. Cover both Codex dynamic tools and the actual FastMCP
call path. Audit other exposed callbacks such as checklist updates: explicitly
classify telemetry/no-op compatibility versus state-changing actions.

Preserve idempotent historical receipt lookup without granting new write access.
Retain human repair and existing generic planner authorization. New required
agent context must not accidentally prohibit legitimate controller commands.

Acceptance: a retired generation cannot patch or submit after a new execution
starts; a staged execution cannot change grades or construct another region;
all rejections leave domain outputs/topology unchanged. Human repair still works.

### 04 — Unify submission identity and rejection outcomes

Slices 04 and 05 form one integration milestone. Define and persist their
obligation/effect identity in slice 02, and land the runtime wiring together if
separate changes would leave new submission behavior without owned closure.
Focused slice-04 tests may pass first; the milestone is not accepted until
slice 05's joined closure cases pass.

Route first submit and resubmit through canonical identity validation. Remove
the non-decision early acknowledgement that ignores new arguments. For empty
submit, compare the frozen effective draft/grades without recapturing a mutable
workspace as a new candidate. A retry is a receipt lookup for the same authored
intent; later file changes are separately rejected/detected by the boundary.

Move planner prerequisites through the structured rejection path. Reuse and
generalize existing rejection records/allowances rather than introducing another
counter. Define stable delivery identity for both transports, including retries
after response loss. Bound malformed envelope calls that never reach domain
decoding at the owning ingress; preserve domain diagnostic paths and separate
transport errors from answer errors. Remove competing adapter/domain counters
for the same allowance. Keep decision-v1's existing one-execution repair limits.

Acceptance: identical redelivery is not charged twice; conflicting content is
rejected; distinct invalid calls consume the applicable allowance; exhaustion
survives restart. Candidate-check/environment failures retain their current
classification and authorized recovery behavior. Post-commit effect failures
never masquerade as permission to replace a staged answer.

### 05 — Make staged completion a durable obligation

Connect successful staging to the explicit completion contract and durable
effect intent. Remove submission-family-dependent optional terminal policy.
Adapters declare supported closure capabilities through typed interfaces;
unsupported combinations fail preflight before work starts. Preserve runner
selection/configuration behavior and existing graph-capability restrictions;
this slice does not add graph support to previously unsupported configurations.
Do not silently fall back to another runner or require host PID evidence from a
non-process-owning runner.

Implement the Codex and other supported graph-adapter translations. Stop delivery is
idempotent and correlated to the exact execution/turn. Freeze mutation access
before issuing stop; record trusted observations after delivery. A natural turn
completion racing the stop must be handled using actual evidence rather than
requiring an interrupt solely to label the result successful.

Acceptance: plain/general, advisory and decision submissions either reach trusted
completion or bounded recovery without another LLM call. Missing stop hook,
blocked/failed stop write, lost acknowledgement, duplicate delivery, natural
completion, unrelated terminal notification and absent terminal notification
have explicit outcomes. Snapshot publication remains intact. No stop effect
waits on its own execution's worktree lock.

### 06 — Drain the actual writer before recovery or handoff

Repair nested task cancellation and exact runner ownership using
`process_ownership.py` and the existing quiescence fence. The owner must cover
the actual runner task and its owned process resources, not merely the wrapper
task. Cancellation must propagate and be joined, including during metadata wait,
tool execution, staging and stop delivery. Repeated cancellation must not bypass
cleanup. Bounded escalation targets only the known owned process resources.

Separate durable recovery intent from filesystem capture/restoration when needed
to ensure capture cannot race a still-writing child. Stop/exit observations are
evidence, not permission to finalize an unwitnessed answer. If quiescence cannot
be proved, retain the existing blocked/stopping fence and diagnostic; do not
release workspace authority because a timer expired.

Acceptance: real disposable child processes demonstrate that no write occurs
after restoration begins or workspace ownership transfers. Cover internal
rejection-budget cancellation as well as pause, cancel, clarification, liveness
replacement and server shutdown. Cancellation never becomes successful work.

### 07 — Align the existing supervisor, leases and retry budgets

Update the current signal-consumer supervisor and graph driver to consult the
same obligation/deadline queries. Put pure deadline and retry eligibility rules
under the existing graph authority; keep polling, process inspection and signal
delivery in the runtime. Preserve bounded maintained readers and existing
canonical reconciliation events. Do not introduce a second monitoring loop.

Test three source-level risks before deciding what to change: runtime-observation
timestamps included in semantic progress fingerprints; choosing one staged
attempt by execution-ID order rather than earliest deadline; and using the last
40 global observations to infer health of every active execution. Repeated
healthy observations must not reset work-progress budgets. Missing observations
must not be treated as definitive proof of process death.

Move the graph driver's per-invocation orphan-recovery allowance into existing
durable retry accounting if it still controls domain outcomes. Retain local
deduplication only as an optimization. Ordinary health renewal, outbox backoff,
rejection budgets and execution retries have different meanings; give each one
an existing canonical owner and avoid charging the same failure twice.

Acceptance: an alive but overdue staged runner is recovered despite heartbeats;
the earliest overdue attempt is serviced; restart and driver replacement cannot
reset budgets or deadlines; a silent pre-submit execution follows the explicit
budget policy; long-running bounded tools are not mistaken for dead runners.

### 08 — Align run lifecycle, waiting and completion readback

Trace start/pause/resume/cancel, clarification and approval from API/REST/MCP
through the signal queue, graph transitions, quiescence and workflow status.
Document one explicit mapping of graph applied state to product status and
pending intent. Reuse the existing signal consumer as the lifecycle writer.
Keep `202 Accepted` distinct from an applied transition. Human answers must bind
the current pending action and cannot revive stale execution authority.

Derive dispatch admission and terminal eligibility from canonical lifecycle,
outstanding attempts and effect obligations, with local ownership checks as
additional physical constraints. Completion must account for required cleanup
and recovery; classify telemetry-only outbox work separately so it does not
indefinitely prevent completion. Resume uses fresh authority and supported
recovery behavior, including operator-only reopening of failed runs.

Expose truthful staged/stopping/recovering/blocked reasons through existing
bounded health/runtime-health readers and UI consumers. Keep supervision and
workflow mirrors rebuildable. Add fields only when existing response fields
cannot represent the distinction; validate API changes and update documentation.

Acceptance: pending pause cannot admit another agent; resume waits for safe
recovery; duplicate signals/answers are idempotent; completed/cancelled readback
does not hide an unresolved writer. Existing approval permissions remain intact.

### 09 — Prove restart and adverse ordering through production boundaries

Extend the existing crash-matrix, outbox, liveness and real-transport fixtures.
Use scripted transports whose completion depends on observing the requested
action; do not unconditionally manufacture `terminal_answer_completed`.

Required cases:

- Crash before staging commit, after commit before acknowledgement, after stop
  intent before delivery, after delivery before observation, and after witness
  before finalization.
- Duplicate/reordered delivery, conflicting resubmit, stale callback during a
  replacement execution, and cancellation racing staging/finalization.
- Successful plain successor-planner submission followed by silence from an
  alive app-server; controller closes it or records bounded recovery, with no
  worker dispatch until safe finalization/recovery permits it.
- A child that ignores graceful stop, and missing/uninspectable process evidence.
- Recovery restoration/effect failure and retry exhaustion after restart.
- Lost/rebuilt supervision cache and checkpoint; unchanged canonical authority.

Assert outputs, graph topology, lease ownership, durable receipts, filesystem
state, process termination and operator status. A passing individual component
test does not replace a joined reproduction of the incident.

### 10 — Remove superseded policy and close the handoff

Remove shadow lifecycle booleans, duplicated rejection/terminal decisions and
obsolete fallback paths once all callers use the canonical policy. Keep local
flags only for physical mechanism, and document why they cannot affect domain
authority. Avoid protocol casts or `Any` that conceal missing required methods.

Update `docs/ARCHITECTURE.md` and this ledger. Run the applicable full gates,
projection closure, and supported deterministic runner conformance cases.
Have an independent reviewer trace each invariant from ingress through durable
transition, effect, restart and readback. Resolve findings and rerun affected
tests. Implementation is complete only when the ledger has evidence for each
slice and retained exceptions are explicit.

## Test routing and validation

Reuse these files before creating redundant fixtures. Paths are relative to the
repository. New narrowly scoped files are acceptable where ownership changes.

| Area | Existing tests |
|---|---|
| Attempt admission, transitions and replay | `tests/unit/test_graph_runner_boundary_commands.py`; projection closure files listed in AGENTS |
| Submission and adapters | `tests/unit/test_general_submission_coordinator.py`, `test_advisory_submission.py`, `test_codex_server_transport.py`, `test_graph_mcp_tools.py` |
| Dispatch, runtime observation, driver | `tests/unit/test_graph_dispatch_on_output.py`, `test_graph_runner_runtime_observed.py`, `test_graph_driver_logic.py`; `tests/integration/test_graph_run_driver.py` |
| Fenced patches and transport parity | `tests/integration/test_graph_patch_acknowledgement_recovery.py`, `test_graph_mcp_dispatcher.py`, `test_graph_mcp_second_runner_smoke.py` |
| Quiescence, restart and liveness | `tests/integration/test_graph_liveness_reconciliation.py`, `test_graph_runner_recovery_dispatch.py`, `test_graph_startup_recovery.py` |
| Atomic effects and crash windows | `tests/integration/test_graph_outbox_crash_points.py`, `test_graph_outbox_durability.py`, `test_graph_outbox_bounded_maintenance.py`, `test_decision_recovery_crash_matrix.py` |
| Signals, human waiting and readback | `tests/unit/test_signal_consumer.py`, `test_graph_completion_disposition_readback.py`; `tests/integration/test_clarification_workflow.py`, `test_graph_api.py` |
| Joined product behavior | `tests/integration/test_recovery_successor_planner_probe.py`, `test_reliable_plan_product_path_qualification.py`; `examples/recovery/deterministic_lifecycle.py` |

Use focused `uv run pytest -n 0 <files>` during a slice; include `--run-slow` for
required marked cases. For projection changes, run the full closure command in
AGENTS and `uv run python scripts/check_graph_projection_boundaries.py`.
Run Ruff, Pyright, module-import and signal-routing checks as applicable. At the
end, use the repository's full test gate; pre-commit already runs that gate when
committing, so avoid an immediately redundant full run. Never bypass hooks.
Run UI tests/type checks if readback consumers change. No paid/live test belongs
in deterministic acceptance.

Use real injected collaborators, temporary files/databases/repos and controllable
transports. No monkeypatching or mock objects. Inject clocks for deadline tests;
do not make tests wait 180 or 300 real seconds. Real child tests must use owned
disposable processes and clean them up on both success and failure. Tests that
need unavailable sandbox capabilities require the normal approval path; record
that limitation without marking the behavior passed.

## Progress ledger and next-session prompt

All slices are currently **not started**. For each slice append: status,
production changes, exact tests/results, invariant coverage, remaining issue,
and next action. Use `implemented`, `behavior verified`, and `blocked` distinctly.
Do not turn prior passing tests or source inspection into new execution evidence.

| Slice | Status | Evidence / next action |
|---|---|---|
| 01 | Not started | Reproduce boundaries; freeze matrix and policies. |
| 02 | Not started | Pure admission and canonical facts. |
| 03 | Not started | Fence mutation paths. |
| 04 | Not started | Submission identity and rejection accounting. |
| 05 | Not started | Durable completion obligation and adapters. |
| 06 | Not started | Writer quiescence before recovery. |
| 07 | Not started | Existing supervisor and durable budgets. |
| 08 | Not started | Run lifecycle, waiting and readback. |
| 09 | Not started | Joined failures and restart matrix. |
| 10 | Not started | Remove old policy and independently validate. |

Suggested handoff prompt:

> Implement `docs/reviews/execution-state-authority-plan-2026-09-22.md` in the
> assigned worktree. Start with the first incomplete slice and keep the ledger
> current. Reuse the existing graph state machine, signal queue, supervisor,
> outbox and process ownership. Preserve distinct run/node/lease/attempt
> responsibilities and remove competing runtime authority. Complete focused
> regressions for each slice, then the joined deterministic acceptance and
> final review. Do not start the live server, mutate live runs, or execute paid
> model probes. Report concrete blockers and evidence without bypassing checks.
