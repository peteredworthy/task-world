# Lifecycle transition ownership

This inventory covers run lifecycle, legacy task and step progression, and their callers. Graph record, snapshot, lease, and execution-attempt machines retain their own owners. The [requirements ledger](centralize-transition-decisions-ledger.md) records bounded validation and the pending final gates for these contracts.

## State and authority

| Value | Classification | Decision owner and invariant |
| --- | --- | --- |
| Legacy `Run.status`, `pause_reason`, `last_error`, `started_at`, `completed_at` | Accepted legacy facts, projected into the workflow row | `workflow/legacy_policy.py` decides legacy run actions; `workflow/commands/status_mutations.py` reloads, guards and appends. The row must have `execution_mode=legacy`. |
| Legacy `Run.current_step_index`, `transition_tracker.counts`; `Step.completed`, `skipped`, `skip_reason`, `human_approval` | Accepted progression facts | Legacy step/gate progression decides the next actionable step and emits the accepted sequence. A manual skip applies only to the current gate step; a repeat/backward transition must respect the tracker. |
| `Task.status`, `current_attempt`, attempts, checklist status/grades, `pending_action_type`, `pending_clarification_id`, `has_verification`, fan-out parent/child IDs | Accepted task facts or immutable task configuration | Legacy task policy decides builder, verifier, approval, clarification, recovery and fan-out edges. A pending action type qualifies the otherwise ambiguous `pending_user_action` status; attempt and grade evidence qualify verification. |
| Attempt output, outcome, error, timing and runner snapshot | Accepted attempt facts | Attempt updates record observed work. An attempt update alone cannot select a task lifecycle status; the task policy consumes its outcome as explicit evidence. |
| `SignalEnqueued`, graph lifecycle obligation and its acknowledgement/receipt | Durable intent and acceptance evidence | The signal consumer applies the mode-specific command after reloading state. A queued request is not an applied transition. Redelivery may not repeat an accepted transition or its required effect. |
| Graph `GraphProjection` run lifecycle, accepted command events | Canonical graph facts | `graph/commands/lifecycle.py` is the graph run decision owner. Legacy `RunModel.status` is compatibility readback only and never grants graph work. |
| Graph public `status`, `pause_reason`, `last_error`, `pending_stop`, `pending_activation`, `available_actions` | Derived view of canonical graph events, durable intent and receipts | `graph_runtime/lifecycle_view.py` projects the public view. Action legality comes from the graph command policy plus explicit signal-admission and finalization facts. A stale workflow row cannot authorize an action. |
| Runner/PID/container liveness, task locks, worktree ownership, registered writers, writer quiescence | Resource ownership facts | Runtime coordinators establish and release these facts. They supply required evidence to a policy or command; they do not choose lifecycle status. A stop declaration waits for its documented physical guarantee. |
| Graph accepted-tree commit request and receipt | Durable effect intent and completion fact | `workflow/graph_finalization.py` owns the effect. Canonical graph `completed` precedes public `completed`; public completion requires the accepted-tree receipt. |

## Decision and producer map

| Production site | Responsibility and boundary |
| --- | --- |
| `workflow/commands/status_mutations.py` | Sole guarded application of semantic legacy run actions and manual skip. Caller-provided status pairs are not authority. It checks the current row/mode and protects read–decide–append with a conditional write in the same transaction. |
| `workflow/legacy_policy.py` | Pure legacy run and manual-gate decisions, including request-flow availability versus fully specified acceptance, intentional stale runner-loss no-op, resume redelivery/rearming, and activity-signal delivery disposition. No database or effects. |
| `workflow/engine/transitions.py` and `workflow/engine/engine.py` | Legacy task and step/gate progression policy and buffered in-memory execution. Run lifecycle facts produced here must use the legacy run owner; the task and step policy must not mutate caller input. |
| `workflow/service.py` | Coordinates task/step work, event persistence, worktree and environment effects, and mode-specific lifecycle application. It cannot treat a prior route or signal check as the final authority. |
| `workflow/commands/clarifications.py` | Reloads the current task, applies clarification/approval task policy, reserves the matching row and derives event status fields from the accepted decision. Request and response IDs are evidence, not arbitrary destinations. |
| `workflow/commands/attempt_and_fanout.py` | Records attempt facts and fan-out child creation/retry. Start and terminal child status changes require the task policy and a guarded current row; parent status follows its own fan-out action. |
| `workflow/commands/run_lifecycle.py` | Creates new runs in `draft` and new tasks in `pending`. Historical snapshot expansion preserves accepted old event shapes for replay; it does not grant a general transition command. |
| `runners/runtime/monitor.py` | Observes runner death and startup liveness. It requests semantic `runner_lost`; the guarded legacy owner rechecks state and no-ops after a terminal or other non-active transition. It ignores graph lifecycle. |
| `api/routers/runs.py`, `api/routers/tasks.py`, `cli/`, `workflow/signals/consumer.py` | Validate request shape/identity, enqueue durable intent where required, and invoke the appropriate owner at application. Manual skip and approval progression use legacy policy. CLI's documented direct-start compatibility path uses the same guarded legacy owner. |
| `graph/commands/lifecycle.py`, `graph_runtime/lifecycle_acceptance.py`, `graph_runtime/lifecycle_view.py` | Graph kernel decides legal edges; acceptance records identified obligations; the view derives readback and actions. Runtime quiescence and finalization are separate physical/effect coordination. |
| `db/projections/` and historical event decoding | Apply accepted facts mechanically. They validate event structure/relationships without rerunning current transition policy, consulting live resources, or performing effects. |

The permanent transition-ownership checker scans production packages for unauthorized event constructors, public generic setters, direct lifecycle writes and direct SQL status updates. It also rejects route-owned human-gate eligibility, monitor-owned runner-loss legality, and caller-inferred `StepCompleted` construction. Display-only gate rendering and startup liveness queries remain narrow, named exceptions. Its event exceptions are limited to current owner functions and creation/projection responsibilities; the former engine/service `StepCompleted` exceptions have been removed. The existing graph-lifecycle checker separately prevents legacy status from authorizing graph execution.

## Completed bounded contracts and removed paths

The completion rounds preserve the ownership table above and close the bounded
handoff gaps as follows:

| Round | Completed contract |
| --- | --- |
| P | Conditional immediate, forward, backward and self-loop progression serializes the exact tracker snapshot chosen by `decide_transition_conditions`; unconditional transitions carry no conditional count. Replay and duplicate projection apply the accepted payload mechanically. |
| M | Manual skip reserves and reloads the current legacy authority, emits one exact progression batch, and returns a typed terminal, stay-paused or physical-rearm disposition. A durable progression identity fences stale same-index delivery. |
| G | Graph automatic clarification continuation is a graph-kernel request/delivery decision bound to the answered request and exact PAUSE/RESUME obligations. Legacy row state cannot authorize it; newer operator pause, queued cancel, failed reopen rules and finalization remain canonical. |
| O | The mutable private task applicator, nine public `transition_*` wrappers and `check_step_progression`/`check_run_completion` were removed with their engine/workflow exports. Legacy scenario tests use a test-only adapter over the public pure decisions. The checker permanently rejects those retired names. |
| A | Readback distinguishes an initiable action from missing required request input. Legacy and graph resume flows require the operator's explicit replacement runner/configuration; UI, REST schema and signal application consume the same typed contract. |

Removed production decision paths are therefore: public generic run/task status
setters and step-index rewind commands; route-owned manual-gate and human-gate
legality; monitor-owned run-status filtering; caller-created step completion,
repeat and jump facts; graph continuation reason tables outside the kernel; the
mutable transition adapters listed above; and UI-owned lifecycle availability
tables. Historical event models remain public for decoding. Projectors may
pattern-match accepted events, and creation/snapshot expansion may construct
initial historical facts; neither is transition authority.

The remaining production exceptions are responsibility-scoped rather than
module allowlists:

- `handle_create_run` and snapshot expansion create initial `pending` facts.
- Named semantic command handlers construct only their accepted event types
  after pure-decision acceptance; event factories raise on rejected decisions.
- `db/projections/` and accepted-history decoders apply or decode existing facts.
- `WorkflowEngine` is the synchronous, in-memory policy coordinator used inside
  a guarded service operation or isolated engine tests; it owns no runner/PID,
  database, Git or worktree effect.
- The CLI legacy start compatibility path applies the same guarded legacy owner
  directly. REST remains signal-first and returns requested, not applied, state.

## `physical_stop_complete` audit

Every production literal `physical_stop_complete=True` belongs to one of the
following evidence categories. The flag never means that a caller merely wants
the target status.

| Sites | Evidence or enclosing contract |
| --- | --- |
| `WorkflowService._apply_terminal_stop`, `apply_pause_run` | Signal delivery occurs between legacy runner invocations. For terminal stop the consumer has removed active workflow ownership; `_apply_terminal_stop` performs the terminal effect reservation/capture/receipt protocol. Pause application follows the accepted STOPPING request. The service reloads and guarded application rechecks the row before append. |
| `_pause_child_run`, `_cancel_child_run` | Retained legacy child-control compatibility helpers operate only at the between-invocation service boundary. They first record STOP where needed and persist paused-at attempt evidence. No product path calls them after parent/child run control retirement; they are not authority for graph runs. |
| Initial, script, verification, fan-out, recovery-skip/abandon and force-accept progression; `_resolve_run_completion_transition`; manual skip | These are logical COMPLETE/FAIL/PAUSE consequences after the current synchronous task/script/verifier/recovery action has returned, or while already paused at a manual gate. There is no live runner owned by the decision call. Terminal filesystem effects still use the separate durable terminal-effect identity and receipt. |
| `WorkflowEngine.cancel_run`, `pause_run`, `escalate_requirement` and progression helpers; `_pause_for_progression` | The engine is an in-memory state machine with no external runner/resource ownership. Product service callers invoke it only inside their guarded synchronous operation; the literal asserts that this local coordinator has no outstanding physical stop to perform. |
| `decide_legacy_run_request` | This is request-admission only, as its docstring states. The flag deliberately bypasses application-time physical gating so action availability can be answered; the signal consumer and guarded application must establish physical evidence again before accepting the applied transition. |

Graph lifecycle does not use this legacy flag. Graph PAUSE/CANCEL application
requires exact driver/runner ownership quiescence and an identified lifecycle
obligation/receipt; public completion additionally requires the accepted-tree
commit receipt. The donor branch's terminal ordinal identity was intentionally
not ported: this tree retains the target's stable durable terminal-effect
operation identity, which is reused on redelivery/restart of one operation and
changes for a later terminal episode after recovery.

## Transition table

| Authority and action | Prerequisites | Accepted facts or effect intent | Rejection, deferral or no-op |
| --- | --- | --- | --- |
| Legacy start | Draft; executable user-selected runner | Active, start facts; REST records signal intent before application | Any other state rejects at application; a stale queued start cannot revive a later state. |
| Legacy stop / pause | Active for a new public pause request; stopping for internal application of the accepted request after physical stop evidence | Stopping intent, then paused with reason/error and paused attempt facts | A new public pause/cancel request while stopping rejects and is absent from action readback; missing quiescence defers/rejects internal application; repeat pause with unchanged diagnostics is no-op. |
| Legacy resume | A paused run may expose an initiable resume flow before all input exists; application requires a valid operator-selected runner and resume strategy | Active, selected runner/config, cleared pause diagnostics and resumable attempt facts | A retired/missing runner requires explicit replacement and is never selected automatically; stale/terminal request rejects; revert uses durable worktree reset evidence before its applicable transition. |
| Legacy runner lost | Active at guarded application; observed runner loss | `AgentDiedEvent`, then paused with reason; release owned task locks | Non-active, including completed/cancelled/failed, is an intentional no-op with no status event. |
| Legacy cancel / fail | Active, paused or stopping; physical stop complete | Cancelled/failed accepted fact, then environment/worktree completion effects | Terminal duplicate is no-op; draft or unsafe physical state rejects. |
| Legacy complete | Active and all task/step obligations satisfied | Completed accepted fact and completion effects | Premature or stale completion rejects; duplicate cannot repeat effects. |
| Legacy manual gate skip | Paused for `manual_gate`; supplied step is current actionable step | `StepSkipped`, advance index, resume and evaluate subsequent conditions/gates in one accepted sequence | Wrong/already skipped step, non-gate pause or terminal state rejects without events. |
| Legacy human step approval | Current incomplete step has a human-approval gate in the embedded routine; nonterminal legacy run; explicit actor and time | `StepHumanApprovalRecorded` after guarded run/step reservation, then normal gate reevaluation | Future, completed, nongate or terminal step rejects at application even if a route previously read it as eligible; repeat approval may update the audit fact while still current. |
| Legacy builder start / submit | Eligible pending, revision, recovery or clarification state; submission passes checklist gate | New attempt/building; verifying with current attempt evidence | Illegal state or blocked gate rejects with no progression. |
| Legacy verification / approval / recovery | Correct task status and pending-action kind; grades/attempt limit or explicit recovery evidence | Completed, revision/building, failed or recovering; step progression follows accepted task result | Missing required grades, wrong action kind or stale attempt rejects. |
| Legacy resume with phase revert | Paused run; task building or verifying; explicit new attempt ID; worktree reset completed when required | Prior attempt marked reverted; fresh attempt and phase-specific checklist reset, then run resume | Other task state or missing attempt identity rejects. Worktree reset is a separate durable effect and does not itself advance status. |
| Legacy fan-out child result | Building child with an accepted attempt; passed or failed outcome evidence | Child completed or failed and matching attempt fact; parent aggregation requests its own action | Parentless/nonbuilding child, absent attempt or mismatched outcome rejects. Attempt output updates cannot choose task status. |
| Legacy fan-out parent result | Running parent; all children terminal with successful/failed aggregation evidence | Verifying, completed or failed as selected by semantic action and routine verification contract | Missing terminal evidence or verification with failed children rejects. |
| Legacy fan-out reset | Active legacy run, eligible parent and existing child set, failed child ready for retry and quiescent children | Reset parent to running and noncompleted children to pending via an accepted historical event shape | Terminal/graph/stale run, wrong parent or active child rejects; duplicate child-set creation cannot create a second set. |
| Legacy recover to task | Failed or paused run, valid target, explicit new attempt ID and Git restore receipt when requested | Target and downstream task snapshots rewound; step index rewound; separate run action reopens active | Stale task/step facts or failed Git restore reject without accepting the planned rewind. |
| Legacy step progression | Current step tasks terminal, configured condition/gate/repeat context, tracker within limit | Step completion/skip, next index, optional manual-gate pause or backward transition; final step may complete run | Blocked gate pauses; invalid condition/loop limit produces a documented pause/error rather than hidden index movement. |
| Graph accept / start | Draft for accept; queued for kernel start | Queued, then active; public draft start coordinates both | Illegal or terminal command emits rejection; queued signal alone does not apply the edge. |
| Graph pause / resume | Active→pausing→paused after writer quiescence; paused→resuming→active; failed reopen requires operator identity | Canonical graph lifecycle events and identified obligations/receipts | Pending intent blocks conflicting admission; illegal actor/state rejects. |
| Graph cancel / fail | Queued cancel or active/paused→cancelling→cancelled after quiescence; fail from nonterminal | Canonical graph terminal fact | Terminal or unsafe physical state rejects/defers; no legacy status write. |
| Graph complete / finalization | Active; no required effects, open execution attempts or final invariant blockers; then accepted-tree commit receipt | Canonical completed, commit intent, receipt, then public completed | Blockers reject; missing/failed receipt remains finalizing/finalization_failed and can retry without fabricating evidence. |

The application boundary must re-evaluate policy after a queued signal and after any competing write. SQLite event version allocation alone does not guard a decision made from an earlier read. Accepted events and projections commit together with the outbox; replay applies those accepted facts and never executes the policy again.

## Request, acceptance, application and physical completion

REST lifecycle calls return `202` when a signal is durably enqueued. The consumer reloads the current authority before applying it. For graph runs, signal acceptance writes an identified lifecycle obligation and its acknowledgement atomically; the obligation then drives the physical stop or activation work. For legacy runs, an accepted status event can commit before `SignalProcessed`; redelivery rechecks the current status and acknowledges a stale signal without repeating the status event. CLI legacy start is a local-operator compatibility path that invokes the same guarded legacy action directly. No run status inferred from an API response grants work before application, and no paused, cancelled or publicly completed status bypasses its physical quiescence or finalization receipt contract.
