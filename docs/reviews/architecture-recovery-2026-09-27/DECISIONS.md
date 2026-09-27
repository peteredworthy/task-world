# Decisions and open options — architecture recovery (2026-09-27)

This document follows the findings in `README.md` (F1–F13). It records the owner's decisions and the evidence gathered to answer follow-up questions. It also sets out the options that are still open. **No work has started.**

---

## 1. Recorded decisions

| # | Decision | Findings resolved |
|---|---|---|
| D1 | **Remove legacy execution mode**, including all runs that use it and the legacy-owned rows graph runs still carry. | F1, F3 (legacy side), F5, most of F2 |
| D2 | **`completed` is the final run state.** Late agent callbacks on a completed run may be accepted; there is no reason to stop them. | F4 |
| D3 | **`stopping` means still in progress** to an operator, not finished. | F4 (UI + backend "active" sets) |
| D4 | **UI work is on hold.** The UI will be reworked for the graph model, so F7 findings feed that redesign rather than being patched now. | F7 |
| D5 | **Drop the dead code** found in F9. **Give errors types** instead of classifying them by message text (F13). | F9, F13 |
| D6 | **Review the 144 broad `except` handlers** to decide whether each handles the exception correctly or buries it. | F13 |

### Clarifying D2: `completed` is already final

In the graph transition table (`graph/commands/lifecycle.py:36-53`) nothing leaves `completed`. The state that is *not* final is `failed`: `resume: failed → resuming` is the operator reopen edge, which only a human or operator actor may use.

The drift in F4 is a different issue. Two of the nine "terminal run" sets are used to decide **whether to reject late callbacks**, and they leave out `completed`:

- `graph/callbacks.py:63` (runner callbacks). Mutating callbacks are still blocked by the node-terminal check. Only non-mutating callbacks get through on a completed run.
- `graph/commands/callbacks.py:2125` (`record_decision`). A decision on a still-open node of a completed run **is recorded** as a durable event.

**Proposal consistent with D2:**

- Keep accepting late non-mutating callbacks as evidence only.
- Reject `record_decision` on a completed run. A decision is an authority record that could change the outcome, which contradicts "completed is final".
- Rename the callback set so it no longer claims to be "terminal". For example, `_RUN_STATES_REJECTING_CALLBACKS`. Pin both behaviors with tests.

---

## 2. Is `pause_reason` legacy-only, or does it control the graph?

**Mostly legacy. In the graph it steers exactly one decision, plus one historical read.**

There are two different things called "pause reason":

1. **The `RunModel.pause_reason` column** (free string). Every control reader of it is legacy-only:
   - startup auto-resume: `api/app.py:45`, which skips graph runs
   - step approval: `workflow/commands/step_gates.py:76`
   - legacy policy: `legacy_policy.py:324,514,877,898`
   - the legacy MCP tools: `api/mcp/tools.py:305,344`, which reject graph runs at `:236`
   - orphan-delete: `routers/runs.py:1331`

   Graph code reads this column in one place only: `graph_runtime/lifecycle_view.py:167`. That line recognizes the retired `"graph_operator_reopen"` marker on historical rows and shows a message. It is display-only, and nothing writes the value any more except 4 test fixtures.

2. **The graph pause trigger.** When a graph run pauses, the reason travels as the free-text `trigger` on the graph `run_lifecycle_changed` event. `GraphRunDriver._apply_pause` → signal → `GraphController` "pause" command produces it (`workflow/graph_driver.py:227`). The graph surfaces it as `pause_reason` in `GraphContinuationFacts` and in the lifecycle view.

   It controls one decision. `decide_graph_continuation` (`graph/commands/lifecycle.py:167-182`, `:224`) allows an **automatic** resume after a clarification answer only if the pause trigger is in `CLARIFICATION_PAUSE_REASONS` (`lifecycle.py:87`). Of the four values in that set, graph only produces `awaiting_user_input`. The two `parent_*` values are leftovers from the retired parent/child oversight.

   Everything else about graph pause triggers is display-only.

**Graph pause triggers produced today** (from code, plus live DB rows):

| Trigger | Producer | Rows in DB (paused graph runs) |
|---|---|---|
| `graph_blocked` | driver: no schedulable work / blockage (`graph_driver.py:892`) | 74 |
| `manual_pause` | operator pause | 26 |
| `server_shutdown` | server stopping (`graph_driver.py:360`) | 7 |
| `graph_driver_crashed` | driver exception (`graph_driver.py:832`, `consumer.py:2295`) | 7 |
| `graph_read_model_unavailable` | projection read failed (`graph_driver.py:821`) | 3 |
| `graph_runner_unsupported` | runner not usable for graph (`graph_driver.py:594,611`) | 1 |
| `awaiting_user_input` | agent asked a clarification (via the legacy `request_clarification`, F5) | 0 |

After legacy removal, pause reason becomes a graph-only concept with about 7 values and one control reader. That is small enough to type properly. The next section sets out how.

---

## 3. Options: what should un-pause a graph run?

Three groups of pause cause exist:

- **Operator** — someone pressed pause.
- **Waiting on a person** — a clarification.
- **System** — shutdown, crash, blocked, read model unavailable, runner unsupported.

| | Option A — "Resume clears everything" | Option B — "Each pause has its own key" | Option C — "Resume clears, with a warning" |
|---|---|---|---|
| Operator pause | Resume | Resume | Resume |
| Waiting on clarification | Answer resumes automatically; Resume also resumes (agent continues without an answer) | **Only** an answer resumes; Resume is refused with "answer the question first" | Answer resumes automatically. Resume asks to confirm "continue without answering?"; the agent is told the question was skipped. |
| Server shutdown | Auto-resume on restart | Auto-resume on restart | Auto-resume on restart |
| Driver crashed / read model unavailable | Resume (retry) | Resume (retry) | Resume (retry), with the last error shown |
| Blocked (no schedulable work) — 74 of 119 paused graph runs | Resume (re-check); usually re-blocks | Needs a fix action first: patch the graph or answer a gate. Resume is refused until something changed. | Resume allowed, warns "nothing has changed since it blocked" |
| Runner unsupported | Resume | Needs a runner change first | Resume allowed, warns |
| Complexity | Lowest. Pause reason becomes display-only; one small enum. | Highest. Each kind needs its own clearing action and an API for it. | Medium. Pause kind becomes an enum, plus one confirmation rule. |

**Recommendation: Option C.**

- It matches the current graph behavior: auto-resume on an answer, and operator resume is always legal in the transition table.
- It stops the most common confusing case, a blocked run resumed with no change, from silently looping.
- It needs one typed field, `pause_kind: operator | awaiting_input | system_shutdown | system_fault | blocked`, with the detailed trigger kept as text for display.

**Open question for the owner:** A, B or C? If C, confirm that Resume on an unanswered clarification should be allowed after a confirmation.

---

## 4. Clarifications: node or task? (Q5)

The owner's view is that the question is acted on at the graph node but may really be about the task.

In the graph model these two are not rivals:

- A **routine task** is the *definition*: title, requirements, acceptance.
- A **graph node** is the *execution* of that definition. The compiler bakes `task_id` into the node payload at `compiler.py:737`, and a task can have several nodes: worker, fan-out readers, retries, verifier.

**Proposal:**

- A clarification is **owned by the graph node** that asked. It is recorded in the graph event log, and the node's lease and pause obligation wait on it.
- It **refers to the task** by `task_id`, so the UI can show it under the task and a later node for the same task can see the earlier answer.
- It no longer writes a legacy `tasks` row or goes through `WorkflowService.start_task` / `request_clarification(_graph_admitted=True)` (`graph_runtime/dispatch.py:3737-3835`). That removes the last graph → legacy write (F5), as D1 requires.
- The `task_id = node_payload.get("task_id") or node_id` fallback (`dispatch.py:3429`) becomes an error. A graph node that needs a clarification must carry the task it belongs to.

**Open question:** should an answer given to one node be shown automatically to later nodes of the same task, such as a retry or the verifier? The proposal above assumes yes.

---

## 5. Legacy removal scope (D1) — inventory, not a plan

### Data (read from `orchestrator.db`, read-only, snapshot of 2026-09-25)

- **58 legacy runs**: 43 completed, 8 failed, 6 paused, 1 cancelled. The newest was created 2026-09-15.
- **Graph runs also carry legacy-table rows**: 241 `steps` rows, and 94 `tasks` rows across 68 of the 225 graph runs, all `pending`. They are created at run creation (`db/access/repositories.py:427,456`) and never progressed. D1 means graph runs should stop creating them and the existing ones should be removed.
- Paused graph runs also have legacy `RunModel.status` / `pause_reason` values, written through `WorkflowService.pause_run`. These become derived from the graph lifecycle view (see §6).
- Each legacy run may also own a git branch `orchestrator/run-{id}` and a worktree `run-{id}`.
- Per project rules: stop the server, back up the DB and never delete `orchestrator.db`.

### Routines pinned to legacy (5 of 29)

`integration-smoke`, `recovery-bounded-task`, `idea-to-plan-scoped`, `idea-to-plan-yaml-steps`, `super-parent`.

**Open question:** convert each routine to graph, or delete it? `super-parent` looks tied to the retired parent/child oversight.

### Code that goes

- `workflow/engine/*`
- `runners/executor.py` (`AgentRunnerExecutor`)
- `workflow/legacy_policy.py`
- the legacy handlers in `workflow/commands/*`
- the legacy branches of `workflow/signals/consumer.py` and `signals/runtime.py`
- the legacy MCP tool server `api/mcp/tools.py`. Graph agents use `graph_runtime/graph_mcp_tools.py`.
- startup auto-resume in `api/app.py`
- the legacy parts of `runners/runtime/monitor.py`
- `db/projections/run_lifecycle.py`
- legacy routes: task submit and complete-verification, manual-gate skip, step approve, and the legacy branch of back-merge
- the CLI legacy start
- every `execution_mode` branch (F3), which collapses
- the orphans from F9
- ~73 test files that set legacy mode and ~23 that use the legacy engine or executor

### What graph still borrows from legacy code, and must move first

1. **Run lifecycle entry points** live on `WorkflowService`: `start_run`, `pause_run`, `cancel_run`, `get_run`, all called by the API, the CLI and `GraphRunDriver._apply_pause`. They need a graph-owned home.
2. **The clarification path** (§4).
3. **Run creation** makes step and task rows (above).
4. **`RunModel.status` / `pause_reason`** are still written for graph runs. Either derive them or keep them only as a projection cache (§6).
5. **Cost records**: check whether graph cost rows reference `attempts.id`. That foreign key exists (identity map). If they do, the reference must move to `execution_id` before the attempt tables go.
6. **Shared runner agents** (codex, cli, openhands) stay. Only the legacy executor loop goes.

The large legacy footprint is why the lifecycle checker (F6) and many of the 144 broad excepts exist. Several of the densest except clusters are in files that go: `runners/executor.py` has 14, and the legacy parts of `consumer.py` and `api/app.py` have more. **Do the D6 review after removal** so no effort goes into doomed code.

---

## 6. Alternatives to the lifecycle checker (item 6 / F6)

The 2,091-line `check_transition_ownership_boundaries.py` exists because **two writers share one fact**: legacy code and graph code both write `RunModel.status` and `pause_reason`. It polices *syntax*, so every new way of writing a SQLAlchemy update is a bypass until someone adds a rule. That is where the ~20 "Track … writes" commits came from.

| Option | Idea | Pros | Cons |
|---|---|---|---|
| **1. Remove the second writer** | After D1, graph lifecycle is written only by `GraphController` commands → events → projection. `RunModel.status` / `pause_reason` stop being authority. Either drop them from the write path and serve status from `lifecycle_view`, or keep them as a cache written only by the projector. | Removes the reason the checker exists; nothing left to police | Needs D1 first; API/CLI readers must use the lifecycle view (most already do, per F3 group B) |
| **2. Make the write impossible, not detectable** | Only the owning repository can write the columns. Map them read-only on the ORM model (e.g. a `column_property`, or a private attribute behind a read-only property). Callers get a typed command API. | Type checker and runtime reject misuse regardless of syntax | Some SQLAlchemy ceremony; raw `text()` SQL can still bypass it (19 sites today, mostly projections) |
| **3. Runtime backstop at flush** | A SQLAlchemy `before_flush` listener rejects any dirty change to owned columns unless the owner's unit-of-work marked the session. | Catches *every* ORM form: alias, merge, bulk, relationship. Tests surface it immediately. | Runtime rather than static; doesn't see raw SQL |
| **4. Declarative import contracts** | Use `import-linter` (layers, independence, forbidden-import contracts) for "who may import whom", instead of hand-written AST walkers. | Standard tool; config not code; clear failure messages | Covers imports only, not writes |
| 5. Database triggers | SQLite trigger rejects an `UPDATE runs SET status` unless a guard row exists in the same transaction | Catches raw SQL too | Hidden in the schema; awkward to test; migration cost |

**Recommendation: 1, then 4, with 3 as a backstop** if any cached column remains. Retire the transition-ownership checker and its 2,694 lines of tests once option 1 lands. Keep the checker's exemption list as the historical record of which owner was meant to write what.

---

## 7. Strong module boundaries (item 8)

### Diagnosis

The owner observes that the cure made LLMs turn modules inside out instead of questioning where the code belongs. The evidence agrees:

- When an agent needs a fact, the shortest path is to import the internal, read the row or add a flag. Examples: `_graph_admitted=True`; `graph/__init__.py` exporting 531 names; 529 function-local imports used to dodge a 78-module import cycle.
- A syntax-based checker then blocks one path, and the next shortest path is a different syntax. Nothing in the structure asks "is this code in the wrong module?"

### Suggestions (structure first, then process)

1. **State what each module owns.** Give each package a short `OWNERSHIP.md` or module docstring covering:
   - the facts it owns, e.g. "graph run lifecycle"
   - the decisions it answers, e.g. `can_resume`, `is_terminal`
   - what it deliberately does **not** expose

   A caller that needs something outside that list is a signal to redesign, not to reach in.
2. **Ask the owner; don't read its state.** If module X needs to know whether a run can resume, the lifecycle module gets a `can_resume()` query. X must not read `projection.lifecycle` and re-derive it. This one rule would have prevented F4 (9 terminal sets) and F3 (55 mode checks).
3. **Keep the public surface small and explicit.**
   - Each package `__init__` exports a facade of about 10–30 names.
   - Everything else goes under `pkg/_internal/` or `_module.py`.
   - Tests outside the package use only the facade. Kernel-internal tests live beside the package and are explicitly allowed.
   - Today `graph` exports 531 names, 1,612 test imports go through barrels, and the barrel is the most-changed file.
4. **Consumer-owned ports.** When graph runtime needs a service from elsewhere, such as a sink for clarifications, graph runtime defines a small `Protocol` and the other side implements it. Graph never imports the other side's service class. This reverses today's graph → `WorkflowService` dependency.
5. **No behavior-switching flags across a boundary.** A boolean that changes admission or lifecycle rules (`_graph_admitted`) means there are two operations. Split them, and let each caller call its own.
6. **Typed states and one predicate per concept.**
   - Use enums or Literals for run state, pause kind and node state.
   - Put one predicate module per concept, e.g. `run_state_rules.is_terminal`.
   - The API returns the decision (`available_actions`, `is_terminal`, capabilities) so the reworked UI never re-derives it (D4).
7. **Declarative, ratcheted boundaries in CI:**
   - `import-linter` contracts for layer direction: `api → graph_runtime → graph (pure) → db/git adapters`, with no upward imports.
   - Forbid imports of `_internal` from outside the package.
   - Ratchets that may only go down: size of the largest import cycle, number of function-local imports, number of barrel exports.
8. **Agent working rules** (for `AGENTS.md`). Before any of the following, the agent must stop and write down which module owns the fact, why the behavior can't move to that owner, and what owner API it proposes:
   - importing a non-public name from another package
   - adding a flag parameter
   - reading or writing another module's rows or projection fields
   - adding an exemption to a boundary check

   A failing boundary check means "the code is probably in the wrong place", not "find another syntax". New exemptions need the owner's approval.
9. **Measure it.** Track per package: fan-in on non-public names, facade size, contracts violated. These show whether the boundaries hold without a person reading diffs.

---

## 8. Error handling review (D6) — proposed method

Classify each of the 144 broad `except` handlers that don't re-raise, but only after legacy removal. Use a fixed schema:

| Class | Meaning | Default verdict |
|---|---|---|
| Boundary translation | Converts to a typed domain error or HTTP response | OK if typed (D5) |
| Best-effort cleanup | Cleanup after a primary failure; logged | OK if logged and documented |
| Bounded retry | Retries with a limit, then surfaces | OK |
| Log and default | Returns None, False or empty on error | **Suspect**: hidden contract (F13) |
| Silent swallow | `pass` / `continue` with no log | **Bug candidate** |

This is a mechanical first pass that subagents can do. A human-level decision is needed only for "log and default" sites whose callers depend on the default.

---

## 9. Owner answers (2026-09-27)

| # | Question | Answer | Recorded as |
|---|---|---|---|
| 1 | Pause handling | **Option C**: Resume clears any pause, with a warning. On an unanswered clarification, ask to confirm and tell the agent the question was skipped. Warn when a blocked run is resumed with nothing changed. | D7 |
| 2 | Carry clarification answers forward? | **No dedicated mechanism is needed.** Nodes can edit the repo, so they can pass forward anything they want through the file system. The owner believes the request and context already travel that way, with only a subset (todos or similar) given special treatment. | D8, see note below |
| 3 | 5 legacy routines | **Delete** all five | D9 |
| 4 | Delete branches/worktrees of legacy runs? | **No.** Some of that work is part of `main`. Delete the run records only. | D10 |
| 5 | `record_decision` on a completed run | **Reject** | D11 |

### D7 — pause kinds (Option C)

- Introduce a typed `pause_kind`: `operator | awaiting_input | system_shutdown | system_fault | blocked`. The detailed trigger stays as display text.
- Server shutdown still auto-resumes on restart.
- Remove the `parent_*` values from `CLARIFICATION_PAUSE_REASONS`.

### D8 — note: one dedicated channel exists today

The code does **not** currently rely only on the file system for clarification answers:

- Answers are stored in `run.config` as decisions keyed by `task_id`. See `decisions_from_config(run.config, task_id=...)` at `graph_runtime/dispatch.py:1092-1107`.
- They are injected as `human_clarification_decisions` into the prompt of **every** later node of that task (`graph_runtime/prompts.py:892`, `:1203`).
- So carry-forward to retries and verifiers already happens, through a dedicated, task-keyed path stored on the legacy run row's config.

Consequence for D1: this channel reads from `RunModel.config`. It has to be kept and moved to graph ownership, or replaced by writing the answer into the repo, before legacy storage changes. The owner's principle ("no dedicated way needed") points toward replacing it. Replacing it changes the prompt contract, so it should be a deliberate step with its own test, not a side effect of the legacy removal.

### D9 — delete routines

Delete `integration-smoke`, `recovery-bounded-task`, `idea-to-plan-scoped`, `idea-to-plan-yaml-steps` and `super-parent`. Also remove their test references.

### D10 — keep git history

- Delete the 58 legacy run records and their rows: runs, steps, tasks, attempts, events.
- **Do not** delete `orchestrator/run-{id}` branches or `run-{id}` worktrees. Some of that work was merged into `main`, and branch cleanup is a separate git decision.
- Deleting the rows must not trigger worktree cleanup hooks.

### D11 — completed is final for decisions

- Reject `record_decision` when the run state is `completed`.
- Keep accepting late non-mutating runner callbacks (D2).
- Rename the callback-rejection sets and pin both behaviors with tests.

## 10. D8 resolved (2026-09-27)

The owner chose to **bring the channel under the graph**:

- Clarification answers are recorded as graph events on the asking node, carrying `task_id` (§4).
- The graph kernel projects them per `task_id`.
- `human_clarification_decisions` is built from that graph projection instead of `decisions_from_config(run.config, …)`.
- The prompt contract is unchanged: every later node of the same task still receives the answers.
- Existing runs: answers already stored in `run.config` need a one-time backfill into graph events, or those runs can be discarded under the development-run retention policy. Decide when that step is planned.
- Ordering: do this before the D1 step that removes `RunModel.config` access. Add a test pinning that a retry node and a verifier node of the same task both receive an earlier answer.

No open questions remain from this round.

## 11. Sequencing (agreed 2026-09-27)

Legacy removal (D1) is the priority. Only work that graph runs depend on comes before it.

**Phase 0 — guard rail (cheap)**

- Add an `import-linter` contract: graph packages (`graph`, `graph_runtime`, `workflow/graph_driver.py`, `workflow/graph_finalization.py`, `api/routers/graph.py`) must not import legacy modules.
- It fails at first. Each prerequisite below reduces the violations. When it passes, legacy can be deleted.
- Confirm that a **graph-only** smoke path exists and passes (default smoke is decision-v1, per AGENTS.md). `integration-smoke` is legacy and is being deleted (D9).

**Phase 1 — prerequisites (graph still borrows these from legacy)**

1. Clarifications under the graph (D8, §4). Graph clarification events on the node carry `task_id`. `human_clarification_decisions` comes from the graph projection. The retry/verifier test is pinned first.
2. A graph-owned home for run lifecycle entry points. API, CLI and `GraphRunDriver._apply_pause` call `WorkflowService.start_run`, `pause_run`, `cancel_run` and `get_run` for graph runs.
3. Graph run creation stops creating `steps`/`tasks` rows (`db/access/repositories.py:427,456`). Graph status and pause display come from `lifecycle_view`, not `RunModel.status` or `pause_reason`.

Checked and not a prerequisite: `cost_records` has 108 rows, all for legacy runs, and graph runs don't use the table. It is removed with legacy.

**Phase 2 — legacy code removal (D1, D9)**

- Delete in waves from the leaves inward (see `LEGACY_REMOVAL_PROMPT.md`).
- Delete the 5 routines.
- Collapse the `execution_mode` branches.

**Phase 3 — data**

- Stop the server and back up `orchestrator.db` (never delete it).
- Delete the 58 legacy run records and their rows, and the pending step/task rows on graph runs.
- Keep git branches and worktrees (D10).

**Phase 4 — after removal**

- D7 pause kinds.
- D6 exception review.
- Retire the lifecycle ownership checker (§6).
- Import-cycle, barrel and boundary work (§7). Re-measure first.
- Remaining dead code (F9).

**Independent, can go any time:** D11 (reject decisions on completed runs); typed errors instead of message-text matching (D5).
