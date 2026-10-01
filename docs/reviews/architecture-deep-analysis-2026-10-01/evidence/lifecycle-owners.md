# Lifecycle/control ownership evidence

Read-only source trace, 2026-10-01. This records observed responsibilities and derived boundaries; it does not propose a redesign or claim that all terminal predicates are interchangeable.

## Bounded transition and carrier map

| Transition / carrier | Owner and exact evidence | Live entry path | What the carrier decides or proves | Consequence / boundary |
|---|---|---|---|---|
| Operator start/pause/cancel/resume request | `GraphRunLifecycleService.start_run`, `.pause_run`, `.cancel_run`, `.resume_run`, `src/orchestrator/graph_runtime/lifecycle_service.py:282-377` | Graph API route → lifecycle service; service reads `GraphRunLifecycleView.available_actions`, enqueues `WorkflowSignal`, then commits via event outbox | Admits a request against the view observed before enqueue and durably records queued intent. It returns the pre-application legacy `Run` row. | This does not prove the graph transition or physical effect completed. The API response can precede graph-state change. |
| Signal transport/queue | `GraphRunLifecycleService.__init__` and request methods, `lifecycle_service.py:248-263,282-377`; consumer scan/dispatch `workflow/signals/consumer.py:1015-1036,1180-1212` | Persistent event transport → per-run FIFO `SignalConsumer._process_run` | `signal_enqueued` and `signal_processed` are delivery/ack carriers. For lifecycle signals, acknowledgement is atomically paired with an accepted lifecycle obligation. | Queue acknowledgement alone is not “applied”; obligation remains pending until effect receipt. |
| Lifecycle acceptance obligation | `GraphLifecycleSignalAcceptor.accept`, `src/orchestrator/graph_runtime/lifecycle_acceptance.py:82-141`; fold/resolution at `:143-188` | Consumer `_dispatch_event_signal` → `accept` → commit → `_apply_graph_obligation` | Canonical identified work (`signal:<enqueued_position>`) with exact signal/payload identity; records pending/applied/blocked effect status. | It answers whether a queued signal was accepted and whether its effect has a receipt. It is not graph lifecycle state. |
| Public status/action view | `read_graph_lifecycle_view` and `graph_public_actions`, `src/orchestrator/graph_runtime/lifecycle_view.py:63-118,121-361` | API readback and lifecycle service admission; startup recovery also reads it | Derives a bounded product status from graph lifecycle state, stop/activation obligations, history health, and finalization receipt/error. Action set additionally calls kernel `decide_graph_lifecycle`. | Projection/readback owns product interpretation; it must not be treated as a persisted lifecycle transition. Distinct `stopping`, `blocked`, `finalizing`, and `finalization_failed` predicates describe different facts. |
| Applied graph lifecycle | Graph kernel `decide_graph_lifecycle` / `apply_command`, reached through consumer handlers and `GraphRunDriver._bootstrap_graph_lifecycle` (`src/orchestrator/workflow/graph_driver.py:1295-1315`) and resume acceptance (`workflow/signals/consumer.py:1415+`) | Accepted obligation → typed signal handler → graph controller command | Graph aggregate events own applied state (`draft/queued/active/pausing/paused/resuming/cancelling/cancelled/failed/completed`). Controller checks persisted event position inside `BEGIN IMMEDIATE` before append (`graph_runtime/controller.py:420-434`). | This is the source for applied state. API admission and graph command application occur at different times and legitimately re-evaluate against changed canonical state. |
| Execution admission / runtime authority | The named `execution_authority.py` is not present under `src/orchestrator`; actual public kernel query is `execution_admission`, imported by `graph_runtime/controller.py:17-29`, used in `run_agent_mutation_with_admission` at `:194-235`. Projected authority model is `ExecutionAuthorityValue` in `graph/projection_models.py:143-156`. | Agent callback/mutation → controller begins `BEGIN IMMEDIATE`, loads projection, checks actor/execution/node/lease/generation, then mutation and commit | Current execution identity is admitted to perform a specific mutation under an active lease; same DB transaction blocks interleaving lease/stage mutation. | This is per-execution authorization, not lifecycle request admission. Exact “execution_authority.py” ownership claim is unknown because no such module is present. |
| Physical stop / quiescence | `SignalConsumer._quiesce_graph_lifecycle`, `src/orchestrator/workflow/signals/consumer.py:1672-1726`; stop handlers at `:1585-1632` | PAUSE/CANCEL obligation → admission fence → driver task cancellation/drain, configured runner quiescer, safe-effect drain, owner/lease checks → graph lifecycle command | Process-local task/registry facts and durable active-lease facts jointly prove whether stopping can be applied. | The local lock, `_graph_admission_blocked`, task map, generation, and process ownership registry are volatile; durable obligation keeps the request recoverable across restart. The proof checks more than graph state. |
| Driver/outbox effect delivery | `GraphController._handle_command`, `src/orchestrator/graph_runtime/controller.py:420-490`; event mapping `graph_runtime/outbox.py:76-199`; dispatcher at `:202-280,486-617` | Driver runtime command → atomic graph event + outbox row → `dispatch_pending` → side effect | Graph event is authoritative intent; outbox row is durable required-effect work keyed by event ID, with pending/dispatching/completed/failed and attempt/error fields. | Event/outbox atomicity prevents lost required effects. Outbox delivery is at-least-once; executor must be idempotent on event ID. `dispatching` resets to pending on delivery start/restart (`outbox.py:317-345`). Failed agent-dispatch rows are not automatically equivalent to terminal graph failure. |
| Run driver / restart recovery | `GraphRunDriver.run`, `src/orchestrator/workflow/graph_driver.py:511-614,730-775`; startup selector `api/app.py:185-251`; consumer reconciliation `workflow/signals/consumer.py:300-306,343-510` | App lifespan starts `SignalConsumer` (`api/app.py:427-478`) and schedules startup recovery; startup selects canonical active/stopping/finalizing runs; driver re-enters | Driver owns scheduling and converts expired/orphaned leases and durable outbox work into recovery events; app startup selects/re-arms rather than reconstructing state from legacy status. | Driver task ownership itself is process-local; graph event/outbox/obligation records survive it. `GraphRunDriver` checks runner type/config/worktree before graph execution (`graph_driver.py:511-612`). |
| Worktree finalization receipt | `GraphRunFinalizer.ensure_initial_baseline`, `src/orchestrator/workflow/graph_finalization.py:57-112`; `_ensure_owned` at `:128-209`; `lifecycle_view.py:168-245` reads receipt | Driver observes completed graph → finalizer uses process-external mutation coordinator → request/commit/failure receipt | Canonical accepted tree and `run_worktree_commit_completed` receipt prove the accepted graph tree is committed to the worktree branch. | Graph state `completed` alone is not the product’s final `completed`: view reports `finalizing`/`finalization_failed` until receipt evidence exists. This is an intentional distinct predicate. |

## Findings with status and counterevidence

### A. Lifecycle API admission and effect acceptance are different decisions, not duplicate owners

**Status: OBSERVED.** `GraphRunLifecycleService` checks the readback action set then enqueues the signal (`lifecycle_service.py:282-317,342-377`). The consumer accepts the signal identity and paired acknowledgement (`lifecycle_acceptance.py:82-141`), then performs the effect after commit (`workflow/signals/consumer.py:1038-1103,1202-1212`). The graph kernel command later validates/applies against current graph state (`graph_driver.py:1295-1315`; `controller.py:420-490`).

**Live path and consequence.** API → lifecycle view → signal event → durable obligation → quiescence/preparation/graph command → applied receipt. A request accepted by the API can later be blocked or made stale, and UI readback distinguishes queued intent from applied state.

**Counterevidence.** The API action list and graph command policy both consult `decide_graph_lifecycle` (`lifecycle_view.py:90-115` versus consumer resume/start command paths). That is repeated policy evaluation, but at different time boundaries: the view controls request admission; the kernel controls a later canonical append after asynchronous work and races. Treating them as the same transition owner would erase TOCTOU protection.

**Minimal missing invariant/product question.** Ensure every accepted signal reaches one terminal obligation disposition (`applied`, `blocked`, or explicit stale/no-op) and that readback exposes it. Should a request made valid at enqueue but stale at application be permanently blocked, or acknowledged as a no-op? Current `accept` validates identity/shape, not whether the lifecycle command remains legal at application.

### B. Generic runner admission hides a later graph-capability prerequisite

**Status: DERIVED.** API start/resume check `ensure_executable_agent_runner` (`lifecycle_service.py:282-289,342-352`); consumer checks it again (`workflow/signals/consumer.py:1252-1254,1298-1301`). Driver later has graph-specific supported-runner and graph-capable-configuration checks (`workflow/graph_driver.py:579-612`) after the start/resume obligation was durably accepted. Start prep and arming occur at `consumer.py:1245-1265`; lifecycle obligation application may then be blocked or applied after driver behavior (`:1038-1103`).

**Live path and consequence.** A generally selectable runner can pass request admission yet fail graph-specific requirements after the request has committed. A user-visible start/resume can return successfully while the run remains draft/paused/blocked and a retryable lifecycle obligation carries the later error. The checks represent distinct facts (selectable runner vs graph-capable runner/config), so they are not an accidental duplicate predicate; propagation is unsafe if callers assume the former proves the latter.

**Counterevidence.** Driver checks are deliberate, and lifecycle obligation records preserve a blocked reason for readback/retry; startup recovery selects state from the canonical lifecycle view, not the legacy run row (`api/app.py:185-251`). No source evidence shows the API promises immediate activation.

**Minimal missing invariant/product question.** Is graph runner capability required to be rejected synchronously before accepting start/resume, or is an accepted request plus durable blocked result the intended product contract? A focused disposable proof can use a selectable but graph-unsupported runner config and assert HTTP result, obligation status, graph state, and visible error.

### C. Context-assembly exceptions bypass dispatch's typed deterministic-contract outcome

**Status: OBSERVED for catch placement; DERIVED for end-to-end disposition.** `GraphDispatchExecutor.dispatch` calls `_build_dispatch_context` at `src/orchestrator/graph_runtime/dispatch.py:2671`, before its `AgentConfigError`/`InvalidExecutionContractError` catch at `:2674-2698` and before the later catch at `:2754-2762`. Context assembly resolves stable agent IDs from durable node payload and queries the bound agent (`dispatch.py:1061-1087`; `_graph_agent_id` at `:1152-1171`; `runners/profiles/resolution.py:18-28`). Missing IDs raise `AgentNotFoundError` (`runners/profiles/errors.py:4`, thrown by `profiles/service.py:134,161,183,190`). By contrast, a typed error raised after context assembly is caught and passed to `_invalid_execution_contract` (`dispatch.py:2696-2698,2754-2762,4779-4792`), and the kernel emits `failure_class=invalid_plan_failure`, `error_class=invalid_execution_contract`, `retryable=False`, and node failed (`graph/commands/records.py:251-289).

**Live path and consequence.** Durable `agent_dispatch` outbox item → `_build_dispatch_context` → uncaught resolution exception → `OutboxDispatcher.dispatch_pending` catches generic exceptions and retries up to `max_attempts` (default 3), then marks the outbox row failed (`graph_runtime/outbox.py:202-224,262-280,603-617`). Driver sees a lease with no live execution and independently synthesizes `agent_died` (`workflow/graph_driver.py:1187-1209,1460-1585`). For the no-health/no-changed-action path, kernel records `runtime_death_recovery_required` and node `blocked` (`graph/commands/records.py:517-573`); durable orphan recovery count is separately capped at 3 (`workflow/graph_driver.py:83,1483-1497,1520-1550`). Thus a deterministic broken binding may enter outbox delivery retries plus orphan recovery classification, rather than the typed non-retryable invalid-contract path that an analogous factory/config/contract failure takes.

**Counterevidence.** Outbox attempts are bounded and persisted; driver recovery is also bounded across restart; unresolved nodes carry a durable recovery plan and explicit blocked status, rather than silently receiving an unbounded fresh writer. Some context assembly failures can be transient (read model/DB availability), so generic retry may be intentional. Existing direct resolution test proves missing IDs fail explicitly (`tests/integration/test_agent_identity_profile_dispatch.py:146`), but does not establish public driver disposition equivalence.

**Minimal missing invariant/product question.** At what boundary should deterministic durable-binding failures become terminal, and which errors are retryable infrastructure? The same exception category should not move from “terminal invalid plan” to “retryable missing execution” solely because it occurs before context construction. Confirm whether intended classification is based on error type, failure phase, or whether context construction is allowed to retry.

### D. Process-local ownership facts are intentionally backed by durable lifecycle obligations

**Status: OBSERVED.** `SignalConsumer` stores active tasks/generations/admission fences in memory (`workflow/signals/consumer.py:1634-1670,1672-1726`); quiescence refuses to apply while graph driver owner, runner owner, or active lease remains (`:1704-1717`). Shutdown stops tasks and routes graph runs through quiescence before applying pause (`:308-341`). Lifecycle acceptance stores pause/cancel obligation and blocked/applied receipts canonically (`lifecycle_acceptance.py:82-188`); startup retries blocked obligations and graph startup recovery independently re-arms canonical graph states (`consumer.py:300-306,362-381`; `api/app.py:185-251`).

**Counterevidence.** A new process cannot reconstruct a prior process's in-memory task or lock owner directly; it uses process/runner identity evidence and graph leases. This means an empty local registry is not proof of old runner exit: driver startup handles `ProcessQuiescenceError` before scheduling (`graph_driver.py:730-764`).

**Minimal missing invariant/product question.** Restart tests should state whether each relevant owner is process-local, OS-process-backed, or durable; “no task in this process” cannot silently stand in for physical process quiescence.

## Strongest bounded counterexample for a disposable probe

Use one real temporary SQLite database and public `GraphRunDriver`/`GraphController`, with injected clock/sleep and a deterministic scripted factory; no model, server, shared DB, or source edits. Create two otherwise identical ready worker executions:

1. **Assembly failure:** bind a stable Agent ID in the compiled node, then remove that Agent row before dispatch so `resolve_agent_binding` raises `AgentNotFoundError` at context assembly (outside dispatch catches).
2. **Caught failure:** keep the same valid binding but have the scripted factory raise the exported `AgentConfigError` after context assembly, inside dispatch's typed catches.

Capture `GraphOutboxModel` attempts/status/error, `output_record_accepted` failure class/error class/retryable, lease and node state, `runtime_orphan_recovery_count`, graph lifecycle state, and number of factory invocations. Advance only injected time to make outbox retry due. Expected observable contrast: case 1 takes outbox retry then orphan-recovery path (`runtime_death_recovery_required`/blocked); case 2 takes the immediate terminal invalid-plan path (`invalid_execution_contract`/failed). This isolates the catch boundary and coupled retry owners without relying on elapsed wall time or a live model. A process-restart variant should reopen the same file DB after the failed outbox row and verify recovery does not revive a concluded lease or silently reset persisted budgets.

The probe was run and its complete captured output is in
`lifecycle-dispatch-probe-results.json`; the standalone script is
`probe_dispatch_disposition.py`.

### Observed probe result

Both cases used real temporary SQLite and Git state, one fake clock and the
production `GraphRunDriver`, `GraphController`, `GraphDispatchExecutor`,
`OutboxDispatcher`, and graph event store. The probe uses public module exports
for `GraphRunDriver`, `AgentRunnerType`, `GraphEventStore`, and `AgentConfigError`.
Wall times were 0.948 s and 0.566 s; both `driver.run` calls returned normally
before the 15 s timeout, so the `stopping` lifecycle view is not an artifact of
probe cancellation. Active lease lists were empty. Neither case entered a
runner's `execute` method.

- **Missing bound Agent at context assembly:** the probe called
  `AgentService.delete_agent` directly; it did not exercise the HTTP route.
  Source inspection shows the public DELETE route calls that service and returns
  204 (`api/routers/agents.py:73-82`), while the service deletes and commits
  without checking routine/run references (`runners/profiles/service.py:180-185`).
  Deletion left the embedded routine snapshot bound to the deleted UUID. The
  graph persisted three agent dispatch attempts, then one `agent_died` recovery
  disposition. The worker
  became `blocked` with a `FailureRecord` in phase `runtime`, class
  `infrastructure_failure`, error `runtime_death_recovery_required`,
  `retryable=true`, attempt 1/max 3. There were zero
  `runtime_retry_scheduled` events and no durable orphan-recovery retry count.
  The graph run remained `active`; product lifecycle view was `stopping` with
  only `cancel` available because its non-terminal worker caused a pending stop.
  The legacy run row remained `draft`. No runner factory call or execution
  occurred. The original `Agent not found: <id>` text remained in the failed
  outbox row's `last_error`; the emitted failure record instead used the generic
  reason `runtime_execution_missing_no_callback`, the driver outcome reported
  a downstream missing candidate input, and `GraphRunLifecycleView.last_error`
  was null. The root error is durable in the outbox but was not propagated to
  these user-facing readbacks.
- **Typed error after successful context assembly:** concrete factory raised
  exported `AgentConfigError` inside the typed catch. The dispatch outbox
  row completed after one attempt. The worker became `failed` with a
  `FailureRecord` in phase `dispatch`, class `invalid_plan_failure`, error
  `invalid_execution_contract`, and `retryable=false`. No runtime retry was
  scheduled. The graph run remained `active`; product view was again
  `stopping`, and the legacy row remained `draft`. The factory was called once,
  but runner execution started zero times.

The source-level catch-boundary difference is therefore observable all the way
through durable driver disposition: the missing binding consumes the outbox's
three attempts and is classified as retryable infrastructure recovery, while
the caught runner-configuration error produces a terminal node failure on
the first delivery. This proves differing outcomes for two distinct error
types with a similar “cannot start this bound worker” operator cause; it does
not prove that every context-assembly error should be terminal. Context assembly
can also fail transiently. The current retry taxonomy does not encode that
distinction at the catch boundary.

## Historical fix and existing coverage

- Current worktree history includes commit `18683bcb1` (“Integrate validated architecture recovery and legacy retirement”, 2026-10-01). Its `SignalConsumer` change revalidates an exact identified system-shutdown pause immediately before graph resume acceptance (`consumer.py:1287-1297`, and a second check in `_accept_graph_resume` around `:1532+`). This protects against the shutdown pause being superseded between startup selection and continuation. It is evidence that the async request/acceptance gap is an intentional race boundary.
- `tests/integration/test_graph_lifecycle_acceptance.py:28-117` proves signal acknowledgement and obligation append commit/rollback together and that applied receipt is idempotent; `:122-175` proves an accepted blocked obligation survives empty-DB JSONL bootstrap and is rediscoverable for recovery.
- `tests/integration/test_graph_startup_recovery.py:76-129` proves startup re-arms canonical active graph state without consulting a stale legacy run status. These cover carrier persistence and startup selection, but not the context-assembly-vs-caught-error disposition contrast.
