# Graph kernel state-literal audit

## A. Declared types

- **Attempt state**: `src/orchestrator/graph/projection_models.py:719-728` — `ExecutionAttemptValue.state: Literal["baseline_captured","submission_staged","completion_witnessed","recovery_requested","recovered","finalized"]`. Related `completion_disposition: Literal[...]` at :771-782.
- **Node state**: `src/orchestrator/graph/models.py:234-244` — `class NodeState(str, Enum)`: PLANNED, BLOCKED, READY, LEASED, RUNNING, SUSPENDED, COMPLETED, FAILED, RETIRED, CANCELLED. Used as `NodeModel.state: NodeState | None` (models.py:311). NOTE: in the live projection (`graph/projections.py`), node runtime state is stored as a plain `str` (`node.runtime.state`), not typed against the enum at that layer — comparisons throughout are bare string literals, not `NodeState.X`.
- **Run lifecycle state**: `src/orchestrator/graph/models.py:186-196` — `class RunLifecycleState(str, Enum)`: DRAFT, QUEUED, ACTIVE, PAUSING, PAUSED, RESUMING, CANCELLING, CANCELLED, COMPLETED, FAILED. Used as `RunModel.lifecycle_state`. Live projection again stores/compares as bare `str` (`projection.run_state` / `projection.lifecycle.run_state`, set at projections.py:1177).

## B. Comparison/membership sites (representative, non-test)

**Attempt-state** literals appear (outside projection_models.py) in: `graph/projection_queries.py:662-664`, `graph/projections.py` (~2650-3260, the `_reduce_runner_execution` reducer transitions), `graph/commands/boundary.py` (dozens of sites, ~130-2432 — guards for "advance baseline/submit/complete/recover/finalize"), `graph/commands/lifecycle.py:426-429`, `graph/commands/schedule.py:230`, `workflow/signals/consumer.py:612-824` (counts for telemetry — "how many attempts staged/witnessed/finalized"), `api/routers/graph.py:1079-1081` (same telemetry), `graph_runtime/completion.py:195,265,370`, `graph_runtime/crash_barrier.py:109-131,433-435`, `graph_runtime/dispatch.py` (very heavy use, ~984-4279 — dispatch eligibility, recovery eligibility, callback validation), `graph_runtime/runner_recovery.py:94-96`, `graph_runtime/decision_submission.py:264,916`.

Enclosing-function predicates, e.g.:
- `boundary.py:1850` `attempt.state not in {"baseline_captured","submission_staged","completion_witnessed"}` → "attempt hasn't started recovery yet" (guards `request_recovery`/similar).
- `dispatch.py:2484` `attempt.state in {"recovered","finalized"}` → "attempt is already past active recovery, no further recovery action needed".
- `completion.py:195` `attempt.state != "submission_staged"` → "reject completion witness unless attempt is exactly at staged".

**Node-state** sites (grep restricted to lines containing "state"): concentrated in `graph/callbacks.py:62`, `graph/patch_validator.py:57,86,360`, `graph/projection_queries.py:107`, `graph/projections.py` (many, 412/3660/3779-3839/3947-3952/4096/4961-4965/5486/5744/6423-6574), `graph/scheduler.py:135,151,166,210`, `graph/reliable_plan_policy.py:566`, `graph/commands/schedule.py` (many, ~259-1900), `graph/commands/lifecycle.py:622`, `graph/commands/callbacks.py:2119`, `graph_runtime/joined_reliable_plan_driver.py:964`, `graph_runtime/prompts.py:1367,1394`, `api/presenters/node_evidence.py:946`.

Predicates:
- "node is terminal / no longer actionable": `{"completed","failed","cancelled","retired"}` — the dominant, consistent set.
- "node is still pending scheduling" (not yet leased): `{"planned","blocked","ready"}`.
- "node is pending in the broader sense" (includes in-flight): `{"planned","blocked","ready","leased","running","suspended"}`.
- "node is invalidated by a patch" (`patch_validator.INVALIDATING_NODE_STATES`): `{"retired","cancelled"}` — narrower than "terminal" (excludes completed/failed deliberately, since a patch shouldn't invalidate a node that already succeeded/failed on its own).
- "node is currently running/leased" (`patch_validator.RUNNING_STATES`): `{"running","leased"}`.

**Run-state** sites: `graph/callbacks.py:63`, `graph/patch_validator.py:58`, `graph/projections.py:5569`, `graph/commands/lifecycle.py:56,58`, `graph/commands/schedule.py:565`, `graph/commands/callbacks.py:2125`, `workflow/graph_driver.py:144,540`, `workflow/signals/consumer.py:1803`, `graph_runtime/store.py:4313`, `graph_runtime/recovery.py:27`, `graph_runtime/dispatch.py:2789,4957`.

## C. Predicate groups — agreement / disagreement

1. **Node terminal** `{"completed","failed","cancelled","retired"}` — AGREES everywhere: `callbacks.py:62` (`_TERMINAL_NODE_STATES`), `projections.py:412` (`TERMINAL_GRAPH_NODE_STATES`), `projections.py:3807,3838-3839,4096`, `commands/schedule.py:1720,1791,1829,1900`, `commands/lifecycle.py:622`, `commands/callbacks.py:2119`, `prompts.py:1394`. No disagreement found for this predicate.

2. **Node pending/schedulable** `{"planned","blocked","ready"}` — AGREES: `projections.py:4961,5486`, `commands/schedule.py:259,975,1656`. A broader variant adding in-flight states `{"planned","blocked","ready","leased","running","suspended"}` also agrees across `projections.py:3660,5744` and `commands/schedule.py:1353`. These are two distinct, non-conflicting predicates (schedulable-only vs. not-yet-finished), not a disagreement.

3. **Run terminal — DISAGREEMENT (confirmed, matches the known example).**
   - Excludes `"completed"`: `graph/callbacks.py:63` `_TERMINAL_RUN_STATES = {"cancelled","failed"}` (gates callback acceptance — read at line 106, `if run_state in _TERMINAL_RUN_STATES: return _rejected_stale(...)`); `graph/commands/callbacks.py:2125` `if run_state in {"cancelled","failed"}: ... "terminal run"` (gates `record_decision`).
   - Includes `"completed"`: `graph/commands/lifecycle.py:56` `TERMINAL_RUN_STATES = {"cancelled","completed","failed"}`; `graph_runtime/recovery.py:27` `_TERMINAL_RUN_STATES` same three; `graph_runtime/store.py:4313`; `graph_runtime/dispatch.py:2789,4957`; `workflow/graph_driver.py:144`; `graph/commands/schedule.py:565`.
   - Read `callbacks.py:30-63` and `commands/callbacks.py:2100-2125` in full: **no comment, docstring, or test anchor explains the omission of "completed."** It reads as unexplained/likely-unintentional: a callback (e.g. a stray runner completion signal) or a `record_decision` command arriving after the run has fully **completed** is not rejected as "terminal" by these two guards, while every other terminal-run check in the codebase (lifecycle transitions, recovery, dispatch, driver orphan sweep) treats completed as terminal. This is the disagreement the task description flags as the known example, and inspection confirms it is still present and still unexplained on current `main` (HEAD `a4134972b`).

4. **Node "invalidated by patch"** (`patch_validator.py:57` `{"retired","cancelled"}`) vs **node terminal** (`{"completed","failed","cancelled","retired"}`) — narrower by design (excludes completed/failed): plausibly deliberate (a patch shouldn't need to "invalidate" a node whose own terminal outcome already stands), but there is no comment at `patch_validator.py:57` stating that rationale explicitly — the narrowing is inferable from the name/usage (`patch_validator.py:360`, gating patch target legality) but not documented.

5. **Attempt "not yet finalized" / "actionable"** sets vary by exact membership depending on which transition is being guarded (e.g. `boundary.py:1850` excludes recovery states, `dispatch.py:984-987` excludes recovery states, `crash_barrier.py:128-131` excludes recovery states too) — these three agree with each other (all four use `{"baseline_captured","submission_staged","completion_witnessed","finalized"}` or a 3-of-4 subset for the same "pre-recovery" concept). No disagreement found among these attempt-state groupings; they are consistently scoped per call site's transition semantics rather than reusing one shared name (see D).

## D. Named sets defined in more than one module

- `_TERMINAL_RUN_STATES` / `TERMINAL_RUN_STATES`: `graph/callbacks.py:63` (2 elements), `graph/commands/lifecycle.py:56` (3 elements), `graph_runtime/recovery.py:27` (3 elements) — same name family, **inconsistent membership** (see C.3).
- `terminal_states` (node, local var name reused, not exported): `graph/projections.py:3807`, `graph/commands/schedule.py:1720` — both `{"completed","failed","cancelled","retired"}`, consistent.
- No single shared/importable constant exists for "node terminal" or "run terminal" — every module redefines its own module-private set (`_`-prefixed or bare module-level), so agreement across modules 1/2 is coincidental convention, not enforced by shared code — which is exactly why the run-terminal set was able to drift (C.3).

## E. Node-state transition table / mutation sites

No single generic transition table for node state; mutation is concentrated in **one function**, `_reduce_slice_a_node_update` in `graph/projections.py:1280`, with exactly **2 branches that set `node.runtime.state`**:
- `event_type == "node_state_changed"` (projections.py:1301-1319): generic — sets `state: payload.new_state` from the event payload (`NodeStateChangedPayload`), so the actual transition table lives in whatever emits `node_state_changed` events (schedulers/commands), not in the reducer itself.
- `event_type == "node_retired"` (projections.py:1320-1330): hardcoded — sets `state: "retired"`.

Attempt-state mutation is likewise concentrated in one reducer, `_reduce_runner_execution` (`graph/projections.py:2630`), with 6 hardcoded `"state": "<literal>"` assignments at lines 2782, 2801(read)/2850, 2949, 3066, 3171, 3223 (one per attempt-state transition: baseline_captured, submission_staged, completion_witnessed, recovery_requested, recovered, finalized). Run lifecycle-state mutation is a single site, `graph/projections.py:1177`, generic (`run_state: payload.to_state`), fed by the `TRANSITIONS` table in `graph/commands/lifecycle.py:36-53`.

So: **node state = 1 reducer function, 2 state-setting branches** (1 generic + 1 hardcoded); **attempt state = 1 reducer function, 6 hardcoded branches**; **run state = 1 reducer function, fully generic**, driven by a separate transition table.
