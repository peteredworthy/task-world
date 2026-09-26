# Centralize transition decisions

Use $mind-the-gap to implement this change in an isolated worktree from current main. Read AGENTS.md and establish the current test baseline before editing. Maintain a requirements ledger and use fresh Builder and independent Validator roles as the skill specifies. Attempt the full target, then repeat validation and gap-finding until the acceptance criteria are satisfied.

The goal is to make lifecycle correctness understandable by inspecting the owning transition policy and its invariants. Today, several callers interpret state, select the next state, and construct transition events independently. Centralize those decisions and remove the displaced implementations.

Preserve the completed graph/legacy lifecycle separation. Each state machine should have its own decision owner. Graph run lifecycle, legacy run lifecycle, and legacy task/step progression may remain separate where their responsibilities differ. Document the contracts between them so correctness does not depend on an unexplained combination of statuses and flags. Avoid a universal state machine or a large service that owns unrelated policy and I/O.

Scope: run lifecycle decisions, legacy task lifecycle and step/gate progression, and callers that duplicate or bypass those decisions. Keep unrelated graph record, snapshot, lease, and execution-attempt state machines intact unless a specific change is required to enforce these boundaries. This is an implementation task; an inventory or a new helper that leaves the old decision paths active does not complete it.

Start from current code. The earlier architecture review predates the completed separation; use its discussion of generic status mutation as context, and verify each claim against the current checkout. Inspect these areas in particular:

- workflow/commands/status_mutations.py: UpdateRunStatusCommand, UpdateTaskStatusCommand, and step rewind.
- workflow/engine/transitions.py, workflow/engine/engine.py, and workflow/service.py.
- runners/runtime/monitor.py: runner death and startup recovery.
- api/routers/runs.py: manual gate skipping, approval, resume, and other lifecycle operations.
- workflow/signals/consumer.py and the CLI compatibility paths.
- graph/commands/lifecycle.py, graph_runtime/lifecycle_view.py, and graph callers that independently decide command legality.
- Event producers, public exports, projections, and the existing architectural checks associated with those paths.

The module paths above are beneath src/orchestrator in your checkout.

Implement and validate the following requirements.

R1 — Explicit ownership and invariants.

Inventory each scoped state field, transition producer, legality check, and progression decision. Include pause reasons, current step/attempt, pending actions, and flags when they influence legal transitions. Record whether each value is authoritative state, a derived view, durable intent, or a fact about resource ownership. Assign one decision owner to each state machine and name any coordination invariant between owners. Provide a concise transition table covering actions, prerequisites, resulting facts, and rejection/no-op behavior.

Success: the final inventory accounts for the production decision sites and identifies the replacement for each removed path. A reviewer can locate the rule for a transition without tracing routes, monitors, service methods, and reducers to assemble it.

R2 — Pure transition policy.

Implement or reuse pure domain functions that take typed state, a semantic action, and explicit context, then return a typed decision containing accepted facts/effect intents or a reason for rejection, deferral, or an intentional no-op. Inputs remain unchanged. Time, identity, authorization, and required evidence are explicit inputs. Fetching data, database writes, Git operations, runner control, and notifications remain in coordinators with narrow responsibilities.

Success: table-driven tests cover the documented legal and illegal transitions and their prerequisites. The same inputs produce the same decision without I/O, hidden mutable state, or caller-supplied old/new status pairs acting as authority. Existing helpers are consolidated or removed where they duplicate the policy.

R3 — Semantic commands and one application boundary.

Expose operations that express intent, such as StartRun, RunnerLost, SkipManualGate, ResumeRun, SubmitTask, or CompleteVerification, using names that fit the existing domain. Callers must not choose an arbitrary destination status. Remove or internalize generic status mutation APIs and direct event construction that bypass policy. Keep event models available where decoding and readback require them; distinguish decoding accepted history from producing new transitions.

At application time, load or validate the authoritative state/version and invoke the owning policy. Protect the decision and accepted writes against concurrent changes. Reject or reevaluate stale requests instead of trusting an earlier API check or a supplied old_status. Commit related accepted state changes coherently and preserve documented signal acknowledgement, obligation, and outbox guarantees.

Success: a bypass attempt cannot append an illegal transition; stale competing requests cannot overwrite a later state; duplicate delivery follows a documented idempotency rule without repeating progression or required physical effects.

R4 — Callers request actions; owners decide.

Route API, CLI, workflow engine, service, monitor, startup recovery, and signal-consumer paths through their designated owners. Move manual-step-skip progression and direct runner-loss status decisions into the relevant policies. Preserve lifecycle signal routing. Any retained CLI compatibility path must use the same policy and guarded application boundary, with its exception documented.

Public action availability and domain rejection reasons must derive from the owning policy or its shared pure predicates. Shape validation, authentication, and resource-quiescence checks may remain at their proper boundaries. Revalidation after queuing is required because state can change; it must not introduce a second implementation of transition rules. Keep requested, accepted, applied, and physically completed states distinguishable.

Success: for the same state, actor, and prerequisites, routes, CLI, internal execution, and action readback agree about legal behavior. Race-time changes produce an explicit, documented result. UI code and runtime coordinators do not maintain independent copies of transition tables.

R5 — Preserve independent mechanisms and physical safety.

The graph kernel remains the authority for graph transitions. Legacy policy never advances graph lifecycle, and graph execution never depends on legacy status or pause markers. Retain the recently fixed retention, resume configuration, pause diagnostics, operator reopen, pending-stop admission, writer quiescence, and accepted-tree finalization behavior. Local resource ownership facts are allowed; they must not silently become another lifecycle authority.

Success: mixed graph/legacy tests and stale-row counterexamples still pass. A paused/cancelled/completed declaration cannot precede the physical guarantees its contract requires. Centralization does not remove safety checks merely because they occur outside the policy module.

R6 — Replay remains a projection of accepted facts.

Keep replay reducers mechanical. They apply and validate accepted event structure and relationships without rerunning today's command policy, consulting live runtime facts, or performing effects. Preserve historical event compatibility through explicit adapters when needed. Required effects retain their existing durable intent/receipt and recovery semantics.

Success: supported historical histories rebuild equivalent state, restart resumes or explicitly blocks unfinished work, and repeated recovery does not duplicate accepted transitions or effects. Do not fabricate missing historical evidence or add a database migration framework.

R7 — Enforce the boundary.

Add permanent architectural checks for unauthorized transition event producers, public generic status setters, and direct lifecycle mutation outside designated owners/projectors. Cover the existing monitor and manual-gate bypass patterns with counterexamples. Keep exceptions narrow and justified by responsibilities, rather than exempting entire large modules. Include all relevant production packages and test the checker against representative violations.

Success: adding a new route or monitor that directly chooses and writes a lifecycle status fails the repository gate. Remove obsolete producers and exports; forwarding wrappers alone are insufficient if callers still make the decision.

R8 — Independent behavioral proof and completion.

Before changing each behavior, add or reuse a test that exposes the bypass, inconsistency, stale-state race, or duplicate effect. Preserve valid existing behavior. Do not characterize a known defect as the behavior the implementation must retain.

Independently validate through the real interfaces used by the product: REST/CLI lifecycle requests and action readback, manual gate skip/approval and subsequent progression, monitor-driven runner loss, builder/verifier progression and recovery, terminal-state rejection, duplicate signals, and stale/concurrent requests. Include interacting conditions where they cause the bug, such as terminal completion arriving before an old runner-loss notification. Exercise both graph and legacy runs in one disposable application. Use real SQLite, Git, files, and injected scripted collaborators; no mocks or paid model transport.

Success: each ledger row has observed product-path evidence as well as regression results. Run make test, the affected slow tests, lint/type checks, architectural checks, and required commit hooks. Fix failing checks without bypasses or weakened assertions. Passing tests alone do not replace independent examination of the production decision paths.

Follow the repository's Pydantic, injected-dependency, public-import, async-I/O, and immutable-graph constraints. Do not access the live database, start a live server, or invoke paid models without separate authorization. Extract code along policy and resource boundaries where that makes ownership clearer; class-size reduction is a consequence, not an acceptance criterion. Unrelated marshalling cleanup is outside this task.

Deliver the implementation, the final ownership/transition table, a list of removed decision paths and any remaining justified exceptions, updated architecture documentation, and the completed requirements ledger with exact validation evidence. Completion means the scoped transition rules have identifiable owners, production callers cannot bypass them, graph and legacy remain independent, and all required checks pass.
