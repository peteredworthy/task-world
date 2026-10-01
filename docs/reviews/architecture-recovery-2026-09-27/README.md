# Architecture recovery — why small changes regress (2026-09-27)

Scope: backend `src/orchestrator` (163k LOC, 349 modules), `ui/src` decision sites, `tests/` (503 files, 6,281 test functions), git history (1,316 commits since 2026-02-02). Read-only pass: no production code changed.

Method: AST index of src/scripts/tests (defs, imports incl. function-local, calls, comparisons, SQL, patches, routes/CLI) → import-closure reachability from `cli.main:cli`, `scripts/serve.py`, `api.app.create_app`, `scripts/worker.py` → mechanical scans → seven narrow subagent classifications (tables in `evidence/`) → spot verification of every subagent claim used below. Tools in `tools/` (rebuild index: `python3 tools/build_index.py . /tmp/index.json`).

Builds on, and does not repeat: `docs/reviews/architecture-change-risk-review-2026-09-25.md` and `docs/reviews/execution-attempt-value-audit-2026-09-26.md`.

Evidence tags: **OBSERVED** (code/history), **DERIVED** (mechanical), **LIKELY INTENT**, **CONTRADICTED**, **ORPHANED**, **UNKNOWN**.

---

## 0. What changed since the 25 Sep review

Several of that review's findings no longer hold. Don't re-fix them.

| 25 Sep finding | Current state | Evidence |
|---|---|---|
| Graph drive loop's `_still_active()` reads workflow `RunStatus` | **Resolved.** Reads graph projection `query_run_state` | `workflow/graph_driver.py:789` (OBSERVED) |
| Graph signal effects and `SignalProcessed` not atomic | **Resolved for graph.** `GraphLifecycleSignalAcceptor` appends obligation + `SignalProcessed` in one append, then one commit. **Still non-atomic for legacy**, per the code's own comment | `workflow/signals/consumer.py:1181`, `graph_runtime/lifecycle_acceptance.py` (OBSERVED) |
| Reopen marker in `pause_reason` | **Writer removed; reader kept.** `lifecycle_view.py:167` still branches on `"graph_operator_reopen"`. Only 4 test fixtures write it | see F2 |
| Generic `UpdateRunStatusCommand` | Now policed by a 2,091-line AST checker, not by types | see F6 |

The fragility has **moved**. The graph kernel is now comparatively well-owned. The regression chain has shifted to the **legacy lifecycle**, the **mode-dispatch seams** and the **untyped pause sub-states**.

---

## 1. Questions for the product owner

Each answer resolves at least one finding below. They are phrased as product behavior.

1. **Legacy mode status.** Five routines still pin `execution_mode: legacy` (`recovery-bounded-task`, `integration-smoke`, `idea-to-plan-scoped`, `idea-to-plan-yaml-steps`, `super-parent`). Must legacy runs keep full pause/resume/skip/approve behavior? Or is it acceptable for legacy to be "start and run to end" only, with new lifecycle features going to graph only? (F1, F3)
2. **Kinds of pause.** When a run is paused, which pauses should a plain **Resume** clear? Which must stay paused until a specific act, such as approving a step, answering a question, or fixing the worktree? (F2)
3. **Late reports after completion.** After a graph run has **completed**, should an agent's late read-only callback or decision still be accepted and recorded? Or should everything be rejected, as it is for failed and cancelled runs? (F4)
4. **"Stopping" to an operator.** Is a run in `stopping` finished, meaning stop polling and show the final view, or still in progress? (F4, F7)
5. **Clarifications in graph runs.** Is a question an agent asks during a graph run about a *task* in the legacy sense or about a *graph node*? Does it need to appear in the same task list as legacy clarifications? (F5)
6. **CLI start for legacy.** `orchestrator runs start` starts legacy runs immediately and in-process. The web API queues the start. Is the immediate CLI start deliberate? (F3)
7. **Task "in progress" in the UI.** Should `recovering` and `fan_out_running` tasks count as *in progress* everywhere in the UI? Can the operator send a prompt to a task only while it is `building` or `verifying`? (F7)

---

## 2. Findings

### F1 — Legacy lifecycle regression chain

- **Category:** 4 Contradictory needs behind shared code; 11 Hidden state machine; 15 Lineage
- **Scope:** STABILITY BLOCKER · **Confidence:** HIGH · **Status:** OBSERVED + CONTRADICTED (intent)
- **Concept:** Legacy run lifecycle (pause → resume → rearm; manual skip; redelivery)
- **Observed symptom:** Each fix to resume/pause/skip exposes a neighboring race. That race gets its own fence, and the next fence follows.
- **Detection evidence:**
  - 9 of the 10 most recent commits (`a1defcf0c`, `615a20837`, `f3207f546`, `c17761f9f`, `735c608c1`, `f6f3c8b30`, `bb6f36ff6`, …) add a guard, fence or episode binding to existing `workflow/service.py` and `workflow/signals/consumer.py` code. None changes who owns the fact (`evidence/graph_workflow_coupling.md` §5).
  - Legacy signal handlers commit inside service methods before `SignalProcessed` is appended (`consumer.py:1181` comment). An outer rollback cannot undo them.
  - Legacy is **live**. It is the API default only when requested, but it is selectable via API and CLI, 5 routines pin it, and `legacy_policy.py` was created on 25 Sep and edited on 27 Sep.
  - **CONTRADICTED intent:** `research/recommendations/08-consolidation-and-legacy-shrink.md` says "Do **not** invest in completing the legacy" and prescribes a freeze-or-port inventory. Current work is investing heavily in legacy correctness.
- **Why this creates regressions:** Pause, resume, skip and redelivery share one mutable row (`RunModel.status` + `pause_reason` + `current_step_index`), and commits happen mid-handler. Each operation can observe another's half-applied state. Fences are added one interleaving at a time, so the race class stays open.
- **Affected live paths:** `POST /api/runs/{id}/pause|resume|cancel` and the manual-skip route for legacy runs; `SignalConsumer._handle_signal` → per-type handlers; startup redelivery `consumer.py:2343`; `AgentRunnerMonitor.on_agent_died`.
- **Competing paths:** The graph lifecycle (`graph/commands/lifecycle.py` `TRANSITIONS` + acceptor) already solves this class for graph runs, with an atomic obligation plus ack and position fencing.
- **Resolution gap:** HISTORICAL-INTENT + BEHAVIOR. Is legacy supported, frozen, or scheduled for porting? Which legacy lifecycle actions must survive?
- **Minimal human question:** Q1.
- **Automatable:** PARTIAL. Once the answer is known, the per-routine inventory of legacy-only features is mechanical.

### F2 — `pause_reason` is an untyped hidden sub-state machine

- **Category:** 11 Hidden state machine; 14 Hidden contract load; 6 Resurrection risk
- **Scope:** STABILITY BLOCKER · **Confidence:** HIGH · **Status:** OBSERVED
- **Concept:** Why a run is paused, and therefore what un-pauses it
- **Observed symptom:** A new pause cause, or a renamed one, silently changes resume, auto-resume-on-startup, approval, clarification and MCP behavior in places nobody edited.
- **Detection evidence** (`evidence/pause_reason.md`, 179 hits in 37 files):
  - Type: `str | None` everywhere (`db/orm/models.py:39`, Pydantic, TS). No enum or Literal. The AST checkers restrict *which modules* write it, not *which values* are legal.
  - At least 9 control readers branch on specific values: `legacy_policy.py:324` (`executor_not_started`), `:514,:877` (`manual_gate`), `:898` (clarification), `step_gates.py:76` (approval), `api/app.py:45-69` (startup auto-resume allow list), `routers/runs.py:1331` (`agent_not_running_on_startup` excluded), `mcp/tools.py:305,:344`, `graph/commands/lifecycle.py:87`, `lifecycle_view.py:167`.
  - **Dead or contradicted values:**
    - `"waiting_for_approval"` is compared at `step_gates.py:76` and labelled in `ui/src/lib/pauseReason.ts:29`, but no code in `src` writes it. The writer uses `"awaiting_approval"` (`legacy_policy.py:291`). Verified.
    - `"graph_operator_reopen"` is read for control at `lifecycle_view.py:167`, but its only writers are 4 test fixtures (`test_graph_startup_recovery.py:103`, `test_graph_lifecycle_product_readback.py:1316`, `test_graph_run_driver.py:2143`, …). **Tests are keeping a retired protocol alive.** Verified.
    - 8 values are written with no control reader (`recovered`, `worktree_setup_failed`, `worktree_reset_failed`, `unexpected_error`, `all_steps_complete_but_active`, `fan_out_orphaned`, `no_actionable_tasks`, `executor_exited`).
  - Clarification pause values have two independent definitions: `CLARIFICATION_PAUSE_REASONS` (`graph/commands/lifecycle.py:87`, 4 literals) and `_is_clarification_pause_reason` (`api/routers/clarifications.py:43-60`, 2 literals + `removeprefix("parent_")`). They agree today.
  - The UI reinterprets `manual_pause` (`RunDetail.tsx:141`) and hides it unless `last_error` is set.
  - R08 already counted "4 `pause_reason` allowlists" as unfinished migration debt.
- **Why this creates regressions:** `PAUSED` is really about 8 states whose transitions live in whichever reader checks the string. Adding a pause cause means knowing every reader. Nothing enumerates them.
- **Affected live paths:** resume (API/CLI/signal), startup auto-resume, step approval, clarification answer, MCP agent tools, graph readback.
- **Competing paths:** The graph lifecycle's typed obligation stream vs. string markers. `"graph_operator_reopen"` is the ghost of the latter.
- **Resolution gap:** LIFECYCLE. The legal pause kinds, and which action clears each.
- **Minimal human question:** Q2.
- **Automatable:** PARTIAL. The inventory of values, readers and writers is done (evidence file). Choosing the enum and the clear-by action per value needs Q2.

### F3 — Execution-mode dispatch scatter, and the CLI as a second composition root

- **Category:** 1 Decision scatter; 3 Competing paths
- **Scope:** STABILITY BLOCKER · **Confidence:** HIGH · **Status:** OBSERVED
- **Concept:** "Is this a graph run, and so which rules apply?"
- **Observed symptom:** A lifecycle change made in the API route is missing from the CLI, a startup sweep or the monitor. It behaves differently depending on how the run was touched.
- **Detection evidence** (`evidence/execution_mode.md`, 55 sites):
  - 55 comparisons in 22 modules, all against bare `"graph"`/`"legacy"` strings. `ExecutionMode` exists but no comparison site uses it. `api/routers/runs.py` alone has 18.
  - No shared "is graph run" predicate. 7 background sweeps derive it independently (`api/app.py:146,:406`, `runners/runtime/monitor.py:137,:300`, `consumer.py:2343`, `cost_rollup.py:58`, `repositories.py:693`).
  - `cli/runs.py` imports `WorkflowService`/`RunRepository` directly. It is an independent client, not an API caller.
    - **Start diverges (verified):** the CLI calls `service.apply_start_run()` synchronously for legacy (`cli/runs.py:307-311`). The API always calls `service.start_run()`, which queues a signal (`routers/runs.py:1169`). So legacy start from the CLI bypasses the signal consumer.
    - The status source (`lifecycle_view.status if graph else run.status`) is copy-pasted between the API and the CLI (~15 sites).
    - The API rejects `graph_execution_budget` on non-graph runs (`runs.py:821`). The CLI has no equivalent check.
  - `routers/runs.py` cancel defaults a missing mode to legacy: `getattr(run, "execution_mode", "legacy")`.
  - Back-merge's allowed statuses differ by mode: `{"paused"}` for graph, `{"active","paused"}` for legacy (`runs.py:1765-1770`).
  - The two guard conventions point in opposite directions. The workflow command gates reject graph (~16 sites). `signals/signals.py:188` exempts graph and blocks legacy.
- **Why this creates regressions:** Mode is decided again at each boundary. A fix lands at the boundary the developer was looking at.
- **Affected live paths:** all run routes, CLI `runs create/start/list`, startup recovery, runner monitor, signal enqueue, MCP tools.
- **Competing paths:** API vs CLI start/create; 7 independent sweep predicates.
- **Resolution gap:** OWNERSHIP (who decides "rules for this run") + BEHAVIOR (CLI start semantics).
- **Minimal human question:** Q6.
- **Automatable:** PARTIAL. Replacing literals with the enum and a single predicate is mechanical. Reconciling CLI start semantics needs Q6.

### F4 — "Run is terminal" / "run is active" predicate drift

- **Category:** 2 Rule copies; 1 Decision scatter
- **Scope:** STABILITY BLOCKER · **Confidence:** HIGH · **Status:** OBSERVED; intent UNKNOWN
- **Concept:** When is a run over?
- **Detection evidence** (`evidence/graph_state_predicates.md`):
  - Graph run-terminal sets are defined in 9 places with no shared constant. 7 include `"completed"`. **2 omit it:** `graph/callbacks.py:63` `_TERMINAL_RUN_STATES = {"cancelled","failed"}` and `graph/commands/callbacks.py:2125`. Neither has a comment or test explaining the omission. Effect: a non-mutating callback, or `record_decision`, on a *completed* run passes the run-level guard (`callbacks.py:106`). Mutating callbacks are still stopped by the node-terminal check.
  - Backend "active" = `ACTIVE|PAUSED` in `db/projections/run_lifecycle.py:12`, which excludes `STOPPING`. Its docstring says `is_terminal` means "COMPLETED or FAILED", but the set includes CANCELLED.
  - UI: `ui/src/hooks/useApi.ts:24` `TERMINAL_STATUSES` includes `'stopping'`. The same file at `:54` (`useRun` refetch) does not.
  - Node-terminal sets agree everywhere (`{"completed","failed","cancelled","retired"}`). The drift is specific to run state.
- **Why this creates regressions:** A new run state, or a changed completion rule, must be edited in about 12 places across 2 languages. Missing one gives different accept/poll behavior per surface.
- **Resolution gap:** BEHAVIOR (callbacks after completion; meaning of stopping).
- **Minimal human questions:** Q3, Q4.
- **Automatable:** PARTIAL. Consolidating the agreeing sets is mechanical. The two outliers need Q3.

### F5 — Graph clarification still goes through legacy task machinery

- **Category:** 4 Contradictory needs behind shared code; 8 Identity drift
- **Scope:** STABILITY BLOCKER · **Confidence:** HIGH · **Status:** OBSERVED
- **Concept:** An agent's question to the operator during a graph run
- **Observed symptom:** Tightening legacy task admission or clarification rules breaks graph clarifications, and the reverse.
- **Detection evidence:**
  - `graph_runtime/dispatch.py:3737-3835` `_request_graph_clarification` calls `WorkflowService.start_task(_graph_admitted=True)` and `request_clarification(pause_run=True, _graph_admitted=True)`. These write a legacy task row, a `ClarificationRequest` and workflow events, and queue a PAUSE (`evidence/graph_workflow_coupling.md` Q1). This is the one remaining write-side graph→legacy coupling.
  - `_graph_admitted` is a private-named flag that switches admission semantics inside `WorkflowService` (`service.py:2826-2860`, `:4774-4787`). It is a classic caller-keyed flag.
  - Identity: `dispatch.py:3429` uses `task_id = node_payload.get("task_id") or context.node_id`. When the compiler didn't bake a task id in, a node id silently becomes a task id. There is no task↔node table. The only link is the compile-time payload field `compiler.py:737`.
- **Why this creates regressions:** One function serves two lifecycles with different admission rules. The flag makes the difference invisible at the call signature.
- **Competing paths:** graph clarification pause values in `CLARIFICATION_PAUSE_REASONS` vs legacy `_is_clarification_pause_reason` (F2).
- **Resolution gap:** CONCEPT. Is a graph clarification a task-level or node-level thing?
- **Minimal human question:** Q5.
- **Automatable:** NO (concept decision first).

### F6 — Boundaries enforced by syntactic deny-checkers rather than structure

- **Category:** 7 Load-bearing accident; 13 Test architecture mismatch
- **Scope:** STABILITY BLOCKER (as a mechanism) · **Confidence:** MEDIUM · **Status:** OBSERVED + DERIVED
- **Concept:** Who may write lifecycle facts
- **Observed symptom:** Commits fail pre-commit for reasons unrelated to intent. Meanwhile each new SQLAlchemy write form bypasses the checker until someone notices.
- **Detection evidence:**
  - `scripts/check_*.py` total 3,937 lines. `check_transition_ownership_boundaries.py` is 2,091 lines and has 2,694 lines of tests (`tests/unit/test_transition_ownership_boundaries.py`, 89 tests).
  - 25–26 Sep history has ~20 consecutive commits extending that checker to new write forms: "Track SQLAlchemy alias transition writes", "Guard keyword SQL targets and ORM iterator writes", "Track positional ORM result transition writes", … (OBSERVED).
  - Accidentalness: high. The ownership rule is a denylist over Python syntax, while `RunModel.status` stays a public mutable column. Dependency: high. Pre-commit runs it on every commit. Sensitivity: high. It encodes which module names are exempt.
- **Why this creates regressions:** Legal writers are defined by module path and syntactic shape, not by an API that is the only way to write. Moving code between modules, or writing the same thing another way, trips or evades the check. Either outcome costs a round of fixes.
- **Resolution gap:** CONTRACT. The checker's exemptions are the recovered ownership contract and are worth keeping as documentation. The open question is whether narrowing the write API (private column access, a single transition service per mode) can replace it.
- **Minimal human question:** none needed. This is engineering once F1's intent is known.
- **Automatable:** PARTIAL.

### F7 — The UI re-derives backend decisions with inconsistent rules

- **Category:** 1 Decision scatter; 2 Rule copies
- **Scope:** STABILITY BLOCKER for UI regressions · **Confidence:** HIGH · **Status:** OBSERVED
- **Detection evidence** (`evidence/ui_decisions.md`): 86 non-test literal comparison sites.
  - `RunDetail.tsx:349-351,:378,:637` layers status and mode checks on top of the backend's `available_actions`. `RunCard.tsx:24` correctly uses `available_actions` only.
  - Task "in progress" is implemented in 5 files with different sets: `sharedUtils.ts`, `RunBoard.tsx`, `TaskDetailCard.tsx`, `ActivityFeed.tsx`, and `InspectorPanel.tsx` (prompt eligibility `{'building','verifying'}` only).
  - Graph/legacy feature gating (back-merge, worktree reset) comes from the raw `execution_mode` string. The backend exposes no capability flag.
  - Generated enums (`ui/src/types/generated-enums.ts`) are used only for types. UI-only synthetic statuses (`finalizing`, `finalization_failed`, `blocked`, `error`) are mixed in ad hoc.
- **Why this creates regressions:** Backend rule changes don't reach the 86 UI copies. Tests pass on both sides while the screen shows a stale rule.
- **Resolution gap:** BEHAVIOR (Q4, Q7) + OWNERSHIP (the backend should own actions and capabilities).
- **Automatable:** PARTIAL.

### F8 — The import graph makes local edits global

- **Category:** 7 Load-bearing accident; 9 Object drag (module level)
- **Scope:** STABILITY BLOCKER (medium) · **Confidence:** HIGH (measure), MEDIUM (causal weight) · **Status:** DERIVED
- **Detection evidence:**
  - One module-level import cycle spans **78 modules** (graph_runtime 31, runners 17, workflow 17, db 13). Another **529 function-local imports** in 61 modules, with 91 in `consumer.py` and 60 in `api/app.py`, dodge further cycles.
  - The barrel `graph/__init__.py` has 1,307 lines and re-exports 531 names. It is imported at 471 src sites and 1,612 test sites, and it is the **most-churned file in 90 days (93 commits, 33 fix-like)**. `workflow/__init__.py` (250 names), `runners/__init__.py` (172) and `graph_runtime/__init__.py` (131) follow the same pattern.
  - `workflow/graph_driver.py` (the graph drive loop) still lives in `workflow/`. R08 item 2 flagged this, and it is unchanged.
- **Why this creates regressions:** Adding or moving any graph symbol edits the barrel. Import order inside the cycle decides what is initialized. Lazy imports defer those failures to runtime paths that tests may not hit.
- **Resolution gap:** NONE / MECHANICAL (break the cycle; stop tests importing through barrels) for most of it.
- **Automatable:** YES (measurable with `tools/reach.py`-style SCC check).

### F9 — Ghost paths inside hot files

- **Category:** 5 Ghost overlap; 6 Resurrection risk
- **Scope:** LATENT RISK · **Confidence:** HIGH · **Status:** ORPHANED (verified by grep + git)
- **Detection evidence** (`evidence/ghost_paths.md`):
  - `WorkflowService._pause_child_run`, `_cancel_child_run`, `_resolved_child_run_ids`, `_is_oversight_parent_run`, `_max_child_runs_for_parent` have zero callers. Their call sites were removed in `ad3f374c1` "retire the parent/child oversight layer" (2026-06-14), but the bodies remain in `service.py`, which had 30 commits in 90 days.
    - Don't confuse them with the **live** per-task `work_mode == "oversight"` prompt gating.
  - `graph_runtime/prompts.py:2176` `legacy_reliable_plan_finalization_example` (183 lines, zero references) sits in a file with 18 commits in the last 60 days.
  - 13 zero-caller methods sit in hot files, e.g. `GraphEventStore.read_run_summaries_from_events`, `read_current_materialized_view`, `ensure_read_models`, `replace_run_usage_read_model`; `WorkflowService.wait_for_run_terminal`; `RunRepository.lock_run_for_coordination`; `GraphDispatchExecutor._submit_callback`. Dynamic dispatch was not ruled out; UNKNOWN residual.
  - Pycache-only packages with no sources: `src/orchestrator/{agents,cache,repos,review}/` (deleted March 2026) and `runners/agents/claude_sdk/`. R08 still points at `src/orchestrator/agents/prompts/`, which no longer exists, so the doc is itself a ghost.
  - `graph_runtime/joined_reliable_plan_driver.py` is a disposable test/replay harness in the production package. It builds its own `WorkflowService` and calls `cancel_run`. `check_graph_lifecycle_boundaries.py:25` exempts it. No production importer was found. It is **live-looking lifecycle code that is exempt from the lifecycle rules**. Two subagents disagreed on it; verification sided with "no production importer".
- **Resurrection risk:** Highest for the oversight methods and the orphan store readers. They have plausible names next to live methods and predate later lifecycle fences (F1). Wiring one back in would skip the September fences.
- **Resolution gap:** NONE / MECHANICAL. History shows the retirements were deliberate.
- **Automatable:** YES.

### F10 — Identity drift

- **Category:** 8 Identity drift
- **Scope:** LATENT RISK · **Confidence:** HIGH · **Status:** OBSERVED (`evidence/identity_map.md`)
- **Branch name:** `f"orchestrator/run-{run_id}"` is inlined at 6 sites (`git/worktree.py:356,442,467,527,686`, `workflow/service.py:2049`). A second format, `f"run-{run_id}"`, is used for the legacy worktree directory (`worktree.py:560,695`).
- **Snapshot id:** `sha256(f"runner-{label}-{execution_id}")` is implemented 3 times in `dispatch.py` (`:1830`, `:2080`, `:5294`).
- **Attempt:** `AttemptModel.id` and `AttemptModel.attempt_id` are filled from the same value (`db/projections/task_state.py:66-68`). Foreign keys use `id`. The word `attempt` means an ordinal, a legacy row id, or a graph `execution_id` depending on the module.
- **Step:** stored progression uses positional `step_index` / `current_step_index`, which `StepRepeated` / `RunStepBackward` can change. `c900aba65` moved one acceptance token to event positions. `consumer.py` still locates steps by `skipped_step_index`.
- **Task↔node:** see F5 (fallback `node_id` used as `task_id`).
- **Resolution gap:** MECHANICAL for branch/snapshot helpers. CONCEPT for task↔node (Q5).

### F11 — Node lifecycle has no transition table

- **Category:** 11 Hidden state machine
- **Scope:** LATENT RISK · **Confidence:** MEDIUM · **Status:** OBSERVED
- `NodeState` is an enum (`graph/models.py:234`), but the projection stores and compares bare strings.
- The reducer `_reduce_slice_a_node_update` (`graph/projections.py:1280`) applies `node_state_changed.new_state` generically.
- ~20 command sites in `graph/commands/records.py` and `boundary.py` each decide which new state to emit. Run state has a `TRANSITIONS` table (`graph/commands/lifecycle.py:36`); nodes don't.
- Current node-terminal sets agree, so there is no active drift, but a new node state has no single place to be added.
- **Resolution gap:** LIFECYCLE, mostly answerable from code. Low priority.

### F12 — Execution-attempt representation (reference)

- **Scope:** LATENT RISK. Covered by the 26 Sep audit: 81 fields, 55 nullable, invalid states type-check. Not repeated here.
- Supporting measure: `GraphProjection` is passed to 357 functions. 231 of them only pass it on, and none read identity only. The projection is immutable, so this is dependency breadth, not hydration or lazy-load risk.

### F13 — Hidden contracts in error handling

- **Category:** 14 Hidden contract load
- **Scope:** LATENT RISK · **Confidence:** MEDIUM · **Status:** OBSERVED
- `routers/runs.py:874` picks HTTP 409 vs 422 by searching the exception text for `"consumed"`.
- 144 broad `except Exception` handlers without re-raise in 39 files. Most are in `runners/executor.py` (14), `consumer.py` (12), `dispatch.py` (11) and `api/app.py` (10).
- 2,198 `dict[str, Any]` annotations. Planner and patch code (`patch_validator.py`, `reliable_plan_policy.py`, `commands/patches.py`) handle nodes as raw dicts, while the kernel uses typed projection nodes. The two node representations compete.

---

## 3. Test evidence quality

| Signal | Measure | Reading |
|---|---|---|
| Mocks | `Mock()` in 1 file; 0 mock-interaction asserts | Low tautology risk. Strength. |
| Patching | 48 `patch`/`monkeypatch` sites in 21 files | Contradicts the "no monkeypatching" rule in a small way |
| Real components | 196 files boot app/DB | Mostly INTEGRATION/BEHAVIORAL |
| Private coupling | 83 private-symbol imports in 35 files; 1,612 barrel imports | IMPLEMENTATION-COUPLED through breadth of exports |
| Test-preserved ghost | 4 fixtures write `"graph_operator_reopen"` | Tests keep a retired control path alive (F2) |
| Checker tests | 2,694 lines testing an AST checker | Tests the guard, not the domain rule (F6) |
| Size | `test_graph_commands.py` has 13,251 lines; 12 files over 2,500 lines | Large fixture graphs for single rules. Consistent with rules needing a whole `GraphProjection` (F12). |

No behavioral test was found that pins the two outliers in F4 or the "`waiting_for_approval`" branch in F2. Both are untested either way.

---

## 4. Summary indicators

- **Decision scatter:**
  - "Is graph run" is decided at 55 sites in 22 modules, with no shared predicate.
  - "Run is terminal" is defined 9× in the backend and 2× in the UI, with 3 different sets.
  - "Task in progress" is defined 5× in the UI, with different sets.
- **Rule copies:**
  - Clarification-pause membership: 2 independent definitions.
  - Branch-name derivation: 6 copies, 2 formats.
  - Snapshot-id derivation: 3 copies.
  - Status-source selection: ~15 copies across API and CLI.
- **Competing paths:**
  - CLI vs API run start. They differ for legacy: synchronous start vs queued signal.
  - Graph typed obligations vs legacy string markers for pause intent.
  - Typed projection nodes vs `dict[str, Any]` patch nodes.
- **Ghost overlap / resurrection risk:**
  - 5 orphaned oversight methods and 13 orphaned readers/helpers in hot files.
  - 1 test harness in the production package that is exempt from the lifecycle checker.
  - 5 pycache-only packages.
  - 1 stale research reference.
- **Load-bearing accidents:**
  - A 3,937-line checker suite defines lifecycle ownership.
  - The 531-name barrel is the most-churned file.
  - A 78-module import cycle, plus 529 lazy imports.
- **Identity drift:**
  - `task_id` silently falls back to `node_id`.
  - Duplicate attempt id columns.
  - Positional step identity is still used for lookups.
- **Hidden contract load:**
  - ≥9 control readers of an untyped `pause_reason` with ~20 values. 1 value is compared but never written. 1 value is written only by tests. 8 values are written but never read for control.
  - Error type chosen by message text.
  - 144 swallowed broad excepts.
- **State-machine ambiguity:**
  - Run lifecycle: graph has a table; legacy has fences plus string sub-states.
  - Node lifecycle: no table.
  - Execution attempt: typed Literal but a flat shape (26 Sep audit).
- **Behavioral test coverage:** Strong integration coverage and few mocks. Gaps exist exactly at the drift points (F2 dead branch, F4 outliers).
- **Architectural lineage ambiguity:** High for legacy. R08 says freeze; the last 3 days of commits invest in it (F1). Low for the graph kernel, where the 25 Sep findings were largely acted on.

## 5. Suggested order once the questions are answered (not a refactor plan)

1. Answer Q1. It decides whether F1, F2 and F3 are "harden" or "freeze" work.
2. Mechanical items with no gap: F8 cycle/barrel measurement in CI, F9 orphan removal, F10 branch/snapshot helpers.
3. After Q2–Q4: type `pause_reason`, and define one run-terminal/active predicate exported to the UI (F2, F4, F7).
4. After Q5: decide the graph clarification ownership (F5). That removes the last graph→legacy write.
