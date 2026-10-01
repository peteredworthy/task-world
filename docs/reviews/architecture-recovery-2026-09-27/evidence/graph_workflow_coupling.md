# Graph/Workflow coupling evidence (2026-09-27)

## Q1. Graph-mode calls into WorkflowService / workflow/commands / RunRepository status writes

| Caller | Callee | Fact read/written |
|---|---|---|
| `workflow/graph_driver.py:66,264,479` | `WorkflowService` (type import / injected `create_service` factory) | Driver takes a `create_service` callable; used below |
| `workflow/graph_driver.py:1308` `_get_run` | `service.get_run(run_id)` | READ: full `Run` row (used e.g. for worktree_path) |
| `workflow/graph_driver.py:1315-1321` `_apply_pause` | `read_graph_lifecycle_view(session, run_id)` (graph_runtime) then, only if `"pause" in view.available_actions`, `service.pause_run(run_id, reason, error_detail)` | Gated write: enqueues a PAUSE signal (see Q2 — for graph runs `pause_run` does NOT touch workflow `RunStatus`, only enqueues signal) |
| `workflow/graph_driver.py:1323-1332` `_record_writer_quiescence_failure` | same as above, reason=`"graph_writer_not_quiescent"` | Same gated pause-signal enqueue |
| `workflow/graph_driver.py:1340-1343` `_has_pending_clarification_lifecycle` | `service.has_pending_clarification_lifecycle(run_id)` | READ: `get_pending_actions` (task rows) + signal queue `pending()` — no RunStatus read |
| `graph_runtime/dispatch.py:3737-3835` `_request_graph_clarification` (production dispatch executor, real runtime path) | `WorkflowService(session)`: `get_run`, `get_pending_clarification`, `start_task(..., _graph_admitted=True)`, `request_clarification(..., pause_run=True, _graph_admitted=True, _commit=False)` | WRITE: task row → BUILDING (`start_task`), creates `ClarificationRequest` row, appends `ClarificationRequested` event via `handle_record_clarification_request` (workflow/commands), and **enqueues** `WorkflowSignal.PAUSE` (does not itself flip workflow `RunStatus`) |
| `api/routers/graph.py:868,884,905` (`get_graph_health`, `get_graph_crash_barrier_status`, `get_graph_runtime_health`) | `service.get_run(run_id)` via `Depends(get_workflow_service)` | READ ONLY: existence/404 check before reading graph-native state (GraphEventStore/CrashBarrier) — no lifecycle mutation |
| `graph_runtime/joined_reliable_plan_driver.py:750-856` | `WorkflowService(session)`: `create_run`, `start_run`, `cancel_run(reason="joined restart fence")` | **Not production graph runtime** — this file is a deterministic test/replay harness ("Deterministic decision-v1 cases through the production graph run driver") that bootstraps its own `WorkflowService` to seed/cancel runs for test fixtures. No non-test caller found. |

Net: production graph-mode code's only remaining direct `WorkflowService`/`commands` touch is (a) read-only `get_run` calls guarded by graph-lifecycle-view checks before any write, and (b) `dispatch.py`'s clarification path, which still writes a task row and a `ClarificationRequest`/event through `WorkflowService`/`workflow/commands` and enqueues a PAUSE signal — it does not write `RunStatus` directly. RunStatus/lifecycle writes for graph runs are routed through the signal consumer (Q3) via `GraphLifecycleSignalAcceptor`, not through `WorkflowService.apply_stop_run`/status mutations.

## Q2. `GraphRunDriver._still_active()` (graph_driver.py:789-799)

Quoted:
```python
async def _still_active() -> bool:
    if await self._read_run_state(run_id) != "active":
        return False
    from orchestrator.graph_runtime import has_pending_graph_stop

    async with self._session_factory() as session:
        if await has_pending_graph_stop(session, run_id):
            return False
    # Clarification PAUSE is owned by the signal consumer. Stop the
    # graph loop as soon as its durable lifecycle intent exists.
    return not await self._has_pending_clarification_lifecycle(run_id)
```
`_read_run_state` (line 1292-1301):
```python
async def _read_run_state(self, run_id: str) -> str | None:
    async with self._session_factory() as session:
        projection, _, _ = await GraphEventStore(session).load_projection_with_tail(run_id)
    return query_run_state(projection)
```
This reads the **graph lifecycle projection** (`GraphEventStore` → `query_run_state`), not the workflow row's `RunStatus`. `has_pending_graph_stop` also reads graph-native events (`graph_lifecycle_obligation_accepted/resolved`, `signal_enqueued/processed` on the graph aggregate) in `graph_runtime/lifecycle_acceptance.py`. `_has_pending_clarification_lifecycle` calls `WorkflowService.has_pending_clarification_lifecycle`, a read of task pending-actions + signal queue, not `RunStatus`. So `_still_active()` is now graph-lifecycle-driven, confirming the claimed separation for this method.

## Q3. `workflow/signals/consumer.py` — graph signal handling

Core routing is in `_dispatch_event_signal` (~line 1171-1284). For a run with `execution_mode == "graph"` and signal in `{RUN_START, RESUME, PAUSE, CANCEL}`:
```python
if getattr(run, "execution_mode", "legacy") == "graph" and signal_type in {
    WorkflowSignal.RUN_START, WorkflowSignal.RESUME, WorkflowSignal.PAUSE, WorkflowSignal.CANCEL,
}:
    from orchestrator.graph_runtime import GraphLifecycleSignalAcceptor
    await GraphLifecycleSignalAcceptor().accept(
        session, run_id=run_id, signal_type=signal_type.value,
        enqueued_position=enqueued_position, payload=payload,
    )
    await commit_with_event_outbox(session)
    return await self._apply_graph_obligation(run_id, f"signal:{enqueued_position}")
```
`GraphLifecycleSignalAcceptor.accept` (graph_runtime/lifecycle_acceptance.py:85-141) appends **both** `GraphLifecycleObligationAccepted` and `SignalProcessed` in one `create_wired_event_store_v2(session).append([accepted, acknowledged])` call — i.e. **SignalProcessed IS in the same transaction/commit as the lifecycle-acceptance write** for graph runs (single `commit_with_event_outbox(session)` right after). Only the graph event store (`EventV2Model` rows tagged `graph_lifecycle_obligation_accepted`/`signal_processed`) is written here — no `WorkflowService`, no workflow `RunStatusChanged`, no `RunRepository` status write in this path. Physical effect (actually driving/pausing/cancelling the graph) happens *after* that commit, in `_apply_graph_obligation` (separate transaction(s), calls into `GraphController`/driver).

For **legacy** runs (or graph runs with other signal types), the code falls into the old `self._handle_signal(...)` → per-type handlers (`_handle_run_start`, `_handle_resume`, `_handle_pause`, `_handle_cancel`) which do use `WorkflowService`/legacy status writes, and append `SignalProcessed` separately after the handler succeeds, then commit once at the end of `_dispatch_event_signal` (~line 1284) — same transaction as the handler's writes in the common case, but the docstring explicitly warns some legacy handlers "commit before this method appends SignalProcessed" (comment at line ~1176-1182), i.e. NOT always atomic for legacy.

Order for graph path: (1) `GraphLifecycleSignalAcceptor.accept` appends obligation+SignalProcessed → (2) commit → (3) `_apply_graph_obligation` drives physical effect and later calls `mark_applied`/`mark_blocked` (separate commits).

## Q4. Ownership modules

- **`graph_runtime/lifecycle_acceptance.py`** — owns graph lifecycle *intent* as durable events: appends `GraphLifecycleObligationAccepted`/`Resolved` + `SignalProcessed` atomically (`GraphLifecycleSignalAcceptor`), and read helpers (`has_pending_graph_stop/pause/activation`, `read_graph_continuation_facts`, `latest_graph_lifecycle_blocked_error`) that fold this event stream. Docstring: "The caller owns the acceptance transaction... Physical quiescence and graph commands happen after commit." Importers: `graph_runtime/__init__.py`, `graph_runtime/controller.py`, `graph_runtime/dispatch.py`, `graph_runtime/lifecycle_view.py`, `workflow/signals/consumer.py`.
- **`graph_runtime/lifecycle_view.py`** — read-only "product" projection of graph run status for API/CLI display (`GraphRunLifecycleView`, `graph_public_actions`, `read_graph_lifecycle_view`). Docstring: "The graph event stream decides applied lifecycle... it never advances graph lifecycle." Importers: `api/app.py`, `api/routers/cost_rollup.py`, `api/routers/runs.py`, `cli/runs.py`, `graph_runtime/__init__.py`, `graph_runtime/joined_reliable_plan_driver.py`, `workflow/graph_driver.py`, `workflow/service.py`, `workflow/signals/consumer.py`.
- **`workflow/legacy_policy.py`** — pure decision functions/enums (`LegacyRunAction`, `LegacyTaskRunAction`, `decide_legacy_run_request`, etc.) for the **legacy** run/task lifecycle only; docstring: "The graph kernel owns graph runs. This policy accepts only legacy run facts." Importers: `workflow/__init__.py`, `workflow/commands/{attempt_and_fanout,clarifications,status_mutations,task_run_admission}.py`, `workflow/engine/{engine,transitions}.py`, `workflow/service.py`, `workflow/signals/{consumer,runtime}.py`.

## Q5. Commit-by-commit characterization (all Peter Edworthy, 2026-09-26/27, same day as/after this review)

| Commit | One-sentence fix | Files touched | Guard-added vs ownership-change |
|---|---|---|---|
| `a01e32546` Guard graph continuation observation | Automatic (non-clarification) resume retries were reading a stale/wrong graph position for the preposition barrier; now `retry_facts.observed_graph_position` is threaded through and used, plus a new `graph_resume_preposition_barrier` hook in the consumer | `graph/commands/lifecycle.py`, `graph_runtime/lifecycle_acceptance.py`, `workflow/signals/consumer.py` | New guard/param added to existing code (no ownership change) |
| `4df6842b0` Fence automatic resume from pending stop | An automatic clarification-continuation resume could race ahead of a newer pending stop/pause; graph command layer now rejects `resume` with a `continuation_request_id` when `context.lifecycle_stop_pending`, and the controller now treats such resumes like `schedule_tick`/`record_runner_baseline` for admission purposes | `graph/commands/lifecycle.py`, `graph_runtime/controller.py` | New guard condition added to existing command/controller logic |
| `bb6f36ff6` Close transition feedback races and ownership gaps | `executor_crash` pause could clobber a fresher pause (`refresh_existing=False` added); force-accept-after-failed-run's run-side transition was hardcoded to `REOPEN_AFTER_FORCE_ACCEPT` regardless of the actual decision — moved into `TaskTransitionDecision.run_action` so the engine executes whatever the pure transition function decided | `runners/executor.py`, `workflow/engine/engine.py`, `workflow/engine/transitions.py`, `workflow/service.py`, `workflow/signals/runtime.py` | Mixed: mostly new guard params, but the `run_action` field is a small ownership shift (decision now flows from the pure transition function rather than being asserted by the engine caller) |
| `f6f3c8b30` Fence revert from newer operator pause | A worktree revert could apply against stale evidence if a newer pause happened between read and write; added `(status, pause_reason, last_error)` to the staleness comparison | `workflow/service.py` | New guard condition (extra fields in an existing staleness check) |
| `735c608c1` Fence revert by canonical pause episode | Same-value pause/resume cycles could look "unchanged" to the prior evidence tuple and let a revert slip through; added `_latest_legacy_status_position` (event-stream position, not value) as the canonical fence | `workflow/service.py` | New guard condition, but introduces a new helper reading event-stream position instead of row value — a small move toward event-sourced truth |
| `a1defcf0c` Bind queued legacy resume to pause episode | A queued legacy resume signal could be delivered against a different (newer) pause episode than the one it was queued for; `expected_pause_position`/`resume_signal_position` now threaded from enqueue time through to delivery and compared | `workflow/service.py`, `workflow/signals/consumer.py` | New guard condition (position binding), same architecture |
| `615a20837` Guard legacy resume redelivery rearm | Redelivered resume signals could rearm the workflow off a stale in-memory `Run`; added `reserve_legacy_resume_redelivery` to hold the legacy writer and reload fresh evidence before rearming | `workflow/service.py`, `workflow/signals/consumer.py` | New guard/reservation method added; still uses the legacy writer lock pattern (no ownership change) |
| `f3207f546` Fence first-delivery legacy resume rearm against later pause | Same race as above but for the *first* delivery path (not just redelivery) — renamed `reserve_legacy_resume_redelivery`→`reserve_legacy_resume_rearm` and applied the same reserve-then-recheck pattern to first delivery | `workflow/service.py`, `workflow/signals/consumer.py` | Extends previous commit's guard to a second code path; naming/rename, not ownership change |
| `c17761f9f` Fence manual skip workflow rearm under legacy writer | Manual-skip continuation had the same stale-read rearm race in its own separate code path; added `reserve_legacy_manual_skip_rearm` and switched from an ad hoc "fresh session" re-read to the writer-reservation pattern | `workflow/service.py`, `workflow/signals/consumer.py` | Same fix pattern applied to a third call site; new guard, no ownership change |
| `a4134972b` Record final transition completion review verdict | Docs-only: records the review verdict in the ledger | `docs/reviews/centralize-transition-decisions-ledger.md` | N/A (no code) |

**Pattern**: 9 of 10 commits land on 2026-09-26/27 (i.e., in the day(s) right after/around the 2026-09-25 review), each touching `workflow/service.py` and/or `workflow/signals/consumer.py` (plus `workflow/engine/*` once, `graph/commands/lifecycle.py`/`graph_runtime/controller.py` twice) to close one more specific stale-read/race window (executor crash pause, force-accept run transition, worktree revert staleness, queued-resume binding, redelivery rearm, first-delivery rearm, manual-skip rearm, automatic-resume vs pending-stop, automatic-resume position). Every commit **adds a new guard/fence condition** (an extra comparison, a reservation method, a position/identity binding) onto the existing legacy-writer / signal-consumer machinery rather than changing which subsystem owns the fact. The two graph-side commits (`a01e32546`, `4df6842b0`) are the closest to a structural change (moving decisions into `graph/commands/lifecycle.py` pure functions and threading `observed_graph_position`), but even those add conditions to existing functions rather than relocating ownership. This is consistent with a "whack-a-mole" regression-chain signature: each fix closes one specific race exposed by manual/automated testing of the *same* legacy-resume/pause/rearm surface, rather than a single redesign eliminating the class of races.
