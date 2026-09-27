# Prompt: remove legacy execution mode from task-world

You are removing the **legacy execution mode** from the task-world orchestrator. This is a deletion project, not a redesign. The owner has decided. Do not reopen these decisions; implement them.

Read these first, and only these, before starting:

1. `docs/reviews/architecture-recovery-2026-09-27/DECISIONS.md`. Sections §1, §4, §5, §9, §10 and §11 are your specification.
2. `AGENTS.md` sections on testing and tooling. Always use `uv run`.
3. This prompt.

Do not read `README.md` findings in full. Use them only if a decision references them.

---

## 1. What "done" means

- No production code path for `execution_mode == "legacy"` exists.
  - Every `execution_mode` branch has collapsed to the graph behaviour.
  - The API accepts only `"graph"`, or ignores the field. **The UI is on hold and still sends it, so do not make the API reject a request the UI sends today.** Check `ui/src` for what it sends.
- The legacy engine, executor, legacy policy, legacy signal handling, legacy MCP tools, legacy-only routes and CLI paths, and the 5 legacy routines (D9) are deleted, together with their tests.
- Graph runs no longer touch legacy code. The Phase 0 import contract passes.
- `make test`, `uv run pyright`, `uv run ruff check .`, the pre-commit checks and `make test-graph-qualification` pass.
- Test count reductions are explained in the ledger (§6). Deleted tests are legacy-only tests, never inconvenient graph tests.
- **You do NOT delete data** (Phase 3). You prepare the script and stop. See §8.

---

## 2. Safety rules (non-negotiable)

- Work on a branch `legacy-removal` in a **git worktree** under `worktrees/`.
  - Never `cd` to the main checkout root to run git or tests.
  - Never touch `orchestrator.db`.
  - Never run a server on port 8000.
- Never run `rm orchestrator.db`, never run DB resets, and never delete git branches or worktrees belonging to runs (D10).
- No monkeypatching in committed tests. Use injection. Say "allow list" / "deny list".
- Schema changes need an Alembic migration. `create_all` does not add or drop columns.
- **Boundary checkers** (`scripts/check_*.py`): when you delete a file, remove its entries from their allow lists. **Never add a new exemption to make a check pass.** A failing check means your code is in the wrong place. Stop and fix the placement, or record the problem in the ledger and ask.
- Commit at the end of every wave with a clear message, ending with the attribution lines required by the repo. Never leave a wave half-committed.

---

## 3. Why waves, not one big deletion

A single "delete everything, then fix" pass is **not** recommended here:

- There are 65 production import edges from non-legacy code into legacy modules.
- Roughly 96 test files depend on legacy mode.
- `pyright` runs in strict mode.

Deleting everything at once would produce hundreds of simultaneous errors across modules you haven't read. That would overflow your context, and you would lose the ability to tell a real regression from an expected breakage.

Instead, **delete in waves, and let each wave be big-bang internally**:

1. Measure the wave's blast radius with the tool (§4) **before** deleting.
2. A wave should break at most **~15 production import sites and ~20 test files**. If the tool shows more, split the wave.
3. Within a wave, delete aggressively, then fix what breaks, then get green, then commit.
4. If a wave goes badly (see stop conditions, §7), `git reset --hard` to the wave's starting commit and split it smaller. Don't dig deeper into a broken wave.

---

## 4. Your tools. Use them instead of reading files.

**Dependency report, barrel-aware.** Package `__init__.py` barrels hide real importers. For example, most code imports `WorkflowService` via `orchestrator.workflow`, not `workflow.service`. So plain grep of module paths lies. Use:

```
uv run python docs/reviews/architecture-recovery-2026-09-27/tools/legacy_deps.py --names
uv run python docs/reviews/architecture-recovery-2026-09-27/tools/legacy_deps.py --tests
```

It resolves every `from orchestrator.<pkg> import X` to the module that defines `X`. It prints, for each legacy module, which **non-legacy** modules still import it and which names they use. Edit `LEGACY_PREFIXES` at the top as your classification firms up (§5).

- Run it at the start of each wave to plan.
- Run it at the end of each wave to confirm the count went down.
- Record the "non-legacy production importers" number in the ledger each time. It must fall monotonically, and it must reach 0 before Wave E.

**Reading code economically:**

- Find a symbol with `grep -rn "name" src tests --include='*.py'`.
- Read only the enclosing function with `sed -n 'START,ENDp' file`.
- **Never** open these whole: `workflow/service.py` (5.8k lines), `graph_runtime/dispatch.py` (5.8k), `graph/projections.py` (6.9k), `workflow/signals/consumer.py` (2.4k), `api/routers/runs.py` (1.9k).
- To delete a method from a big file, find its `def` line and the next `def` at the same indent, and delete that range.
- If your environment has cheap subagents, give them mechanical classification jobs. Examples: "for each of these 30 failing tests, is it legacy-only?", or "list every call site of X". Give each one exact files, a fixed output table, and "evidence only". Do not ask them to decide architecture.

**Fast test loop:**

- `make test-changed ARGS=tests/unit` runs only the tests affected by your edits (testmon). Use it inside a wave.
- `uv run pytest <paths> -x -q` for targeted runs.
- Import smoke after deletions: `uv run python -c "from orchestrator.api.app import create_app; create_app()"`
- At the end of each wave: `make test`, `uv run pyright`, `uv run ruff check .`, then `make test-graph-qualification`. Budget about 90 s for qualification.

---

## 5. Classify before you delete: legacy vs shared

Some things inside "legacy-looking" packages are used by graph runs and **must be moved, not deleted**. The dependency report on 2026-09-27 found these. Verify them, because the code may have moved since.

| Item | Used by graph? | Action |
|---|---|---|
| `workflow/engine/errors.py`: `RunFinalizationError`, `GateBlockedError`, `InvalidTransitionError`, `RetiredAgentRunnerError` | Yes: `graph_driver`, `graph_finalization`, runner agents (codex, claude_cli, openhands), `api/errors` | Move the errors graph and runners still raise to a neutral module (e.g. `orchestrator/workflow/errors.py` or `orchestrator/errors.py`). Delete the legacy-only ones. |
| `workflow/commands/run_lifecycle.py`: worktree commit/reset/creation commands, `handle_create_run`, `handle_delete_run`, `expand_run_snapshot_for_projection` | Yes: `graph_finalization`, run creation/deletion, `db/projections/registry` | Keep. Move it out of the legacy `commands` package into a shared run module. |
| `runners/execution/usage.py` (`extract_metrics_and_usage`) | Yes: `graph_runtime/dispatch.py` | Keep and move (e.g. `runners/usage.py`). |
| `runners/execution/output_batcher.py` (`OutputBatcher`) | Used by `api/deps.py` | Check whether any graph path uses the dependency. |
| `api/mcp/graph_dispatcher.py` | **Graph code** | Keep. Only `api/mcp/server.py`, `tools.py` and `clarification_tools.py` are candidates, after checking what `api/app.py` wires for graph agents. |
| `runners/runtime/monitor.py` (`AgentRunnerMonitor`) | Imported by the `claude_cli` runner, which is selectable for graph | Remove only the legacy-run parts. Keep whatever the runner needs. |
| `workflow/agent/clarifications.py`: `decisions_from_config`, `ClarificationQuestion` | Yes: `graph_runtime/dispatch.py` | Replaced by the Phase 1 clarification work (D8). Delete only after that lands. |
| `workflow/agent/prompts.py`: `work_mode == "oversight"` gating | The runner agents use per-task oversight prompts, which are **live**. Don't confuse this with the retired parent/child oversight. | Check each function's callers. |
| `scripts/worker.py` (imports `AgentRunnerExecutor`) | Unknown | Establish whether it serves graph runs before deleting. |
| `state/models.py` (`Run` domain model), `db/access/repositories.py` | Yes: everything | Keep. Remove only legacy fields and methods at the end. |

Rule: **if you cannot show that something is legacy-only, it is shared.** Keep it, move it if needed, and note it in the ledger.

---

## 6. The ledger

Maintain `docs/reviews/architecture-recovery-2026-09-27/removal-ledger.md`. For each wave, record:

- the starting and ending commit
- the modules and functions deleted, and the modules moved (old path → new path)
- the non-legacy production importer count from the tool, before and after
- tests deleted: count, and one reason category per file ("legacy-only behaviour", "legacy routine", "legacy executor")
- tests ported to graph fixtures: count, and what they now cover
- `make test` pass, fail and skip totals before and after
- anything kept because it was ambiguous, and why
- open questions for the owner

This file is your memory. If your context gets long, re-read the ledger and the current wave's plan instead of re-reading source.

---

## 7. Handling failing tests (decide per test, never in bulk)

When a test fails after a deletion, classify it:

1. **Legacy-only.** It creates `execution_mode="legacy"` runs, exercises the legacy engine or executor, or uses one of the 5 deleted routines. **Delete the test.** If only some tests in a file are legacy, delete only those.
2. **Shared behaviour with a legacy fixture.** It tests something graph runs also need (worktree commit, run creation, errors, cost rollup, API shape) but builds the run in legacy mode. **Port the fixture to graph mode** and keep the assertion.
3. **Real regression.** It is a graph or shared test failing because you removed something graph needed. **Fix the code.** Usually this means restoring or relocating the shared piece (§5). Never delete or weaken this test.

**Stop conditions: stop the wave and report in the ledger if any of these happen:**

- More than ~40 failures in class 2 or 3 in one wave. The wave was too big. Reset and split it.
- A fix would need a new behaviour decision not covered by DECISIONS.md.
- A fix would need a new checker exemption, a new flag parameter, or code reaching into another module's internals. Treat this as a placement problem and raise it.
- The qualification gate fails for a reason you can't trace to your change within ~20 minutes of investigation.

---

## 8. The waves

Order matters: **prerequisites first, then from the entry-point leaves inward, then collapse, then schema.**

### Wave 0 — baseline and guard rail (no deletions)

1. Create the worktree and branch. Run `make test`, `uv run pyright` and `make test-graph-qualification`, and record the baseline numbers in the ledger.
2. Confirm that the graph-only smoke (decision-v1 default smoke) passes. It is your safety net once `integration-smoke` is deleted.
3. Add `import-linter` as a dev dependency with one contract: the graph packages (`orchestrator.graph`, `orchestrator.graph_runtime`, `orchestrator.workflow.graph_driver`, `orchestrator.workflow.graph_finalization`, `orchestrator.api.routers.graph`) must not import the legacy modules listed in the tool's `LEGACY_PREFIXES`.
   - It will fail. Record the violation count in the ledger.
   - Do not add it to pre-commit yet. Run it manually each wave.
4. Run the dependency tool and record the starting count (expect about 65).

### Wave 1 — move shared pieces out of legacy packages (pure moves, no behaviour change)

- Do each move from §5's "Keep/move" rows. Update importers and barrel re-exports.
- The tests must pass **unchanged** apart from import paths.
- If a test pins exact barrel exports (e.g. `tests/unit/test_graph_public_exports.py`), update it for the move only.

### Wave 2 — Phase 1 prerequisites (behaviour work; highest care)

Do these as three separate commits. Each one is **test-first**.

**2a. Clarifications under the graph (D8, DECISIONS §4 and §10)**

- First write the pinning test: a retry node and a verifier node of the same task both receive an earlier clarification answer in `human_clarification_decisions`. It must pass on the current code before you change anything.
- Then:
  - Record the clarification request and answer as graph events on the asking node, carrying `task_id`.
  - Build `human_clarification_decisions` from the graph projection instead of `decisions_from_config(run.config, ...)` (`graph_runtime/dispatch.py` around `_request_graph_clarification` and the context builder near line 1092).
  - Remove the `WorkflowService.start_task(_graph_admitted=True)` and `request_clarification(_graph_admitted=True)` calls from graph dispatch.
  - Make the `task_id = ... or node_id` fallback an error.
- Keep the prompt contract identical.

**2b. Graph-owned run lifecycle entry points**

- The API, the CLI and `GraphRunDriver._apply_pause` call `WorkflowService.start_run`, `pause_run`, `cancel_run` and `get_run` for graph runs.
- Give graph runs their own small service in `graph_runtime` that enqueues the same signals and reads the same lifecycle view.
- Point the graph callers at it.
- Behaviour must stay identical: 202 responses and the lifecycle readback tests pass unchanged.

**2c. Graph run creation stops creating `steps`/`tasks` rows**

- Check `db/access/repositories.py` around lines 427 and 456, and whatever calls it for graph runs.
- **Before changing it**, check what the API run response and the UI read from `steps[].tasks[]` for graph runs.
- If the UI depends on those rows for graph runs, **stop and ask the owner**. The UI is on hold (D4). Keeping those rows until the UI rework may be the right call.
- Graph status and pause display must come from `lifecycle_view`.

After Wave 2, the import-linter contract should pass, or be close to passing. Every remaining violation should be a legacy module you are about to delete.

### Wave 3 — delete entry-point leaves

- Legacy MCP tools (`api/mcp/server.py`, `tools.py` and `clarification_tools.py`, if §5 confirmed they are legacy-only) and their wiring in `api/app.py`.
- Legacy-only routes: task submit, complete-verification, task prompt, manual-gate skip, step approve, the legacy branches of back-merge, merge-back, cancel, pause, resume and recover.
- Legacy CLI paths (`cli/runs.py` legacy start via `apply_start_run`).
- The 5 routines (D9) and the tests that use them.
- Remove `run_legacy_lifecycle` from the qualification smoke.

### Wave 4 — delete the legacy executor

- `runners/executor.py` (`AgentRunnerExecutor`) and the legacy-only parts of `runners/execution/*`.
- The legacy parts of `runners/runtime/monitor.py`.
- Startup auto-resume for legacy in `api/app.py`: `_is_startup_recoverable_pause_reason` and the executor re-spawn loop. **Graph startup recovery (`run_graph_startup_recovery_once`) stays.**
- Wiring in `api/deps.py`, and `scripts/worker.py` if §5 showed it is legacy.

### Wave 5 — delete legacy signal handling

- `workflow/signals/runtime.py` (`RunWorkflow`) and the legacy branch of `SignalConsumer._dispatch_event_signal` / `_handle_signal`.
- The legacy delivery decisions imported from `legacy_policy` by `consumer.py`: `decide_legacy_resume_delivery`, manual-skip continuation, activity delivery.
- Graph signal handling via `GraphLifecycleSignalAcceptor` stays untouched.

### Wave 6 — delete the legacy core

- `workflow/engine/*` (except anything moved in Wave 1)
- `workflow/legacy_policy.py`
- the legacy handlers in `workflow/commands/*`
- `workflow/delegation/*`, and the legacy parts of `workflow/agent/*` and `workflow/artifacts/*` (confirm per module with the tool)
- `state/session.py` (`SessionStateManager`)
- `db/projections/run_lifecycle.py` and `task_state.py`, plus their registration in `db/access/event_store_v2.py`, if no graph reader remains
- the legacy methods of `WorkflowService`. Expect most of the class to go. If what remains is only graph-facing, say so in the ledger rather than restructuring it now.
- the orphaned methods from README F9 while you are there: parent/child oversight methods, `legacy_reliable_plan_finalization_example`, and the zero-caller store/service methods. Re-check each has zero callers first.

At the end of Wave 6, the dependency tool must report **0** non-legacy importers. Delete `LEGACY_PREFIXES` entries as modules disappear.

### Wave 7 — collapse `execution_mode`

- Remove every remaining `execution_mode` branch (about 55 at start; recount with `grep -rn execution_mode src`) so that only graph behaviour is left.
- Keep the field for API compatibility (§1). Default it to and validate it as `"graph"`. Replace the string literals with the `ExecutionMode` enum.
- Remove the legacy entries from the boundary checkers' allow lists. If `check_transition_ownership_boundaries.py` now has nothing left to police, leave it in place and note it in the ledger. Its retirement is a separate, later step (DECISIONS §6).

### Wave 8 — schema (prepare only; stop before running against real data)

- Write the Alembic migration that drops legacy-only columns and tables that no code reads any more. Candidates: `cost_records` (legacy-only per 2026-09-27 data); `attempts`, `tasks`, `steps` and checklist tables **only if** Wave 2c removed all graph readers.
- The migration must run against an in-memory or test database in the test suite. **Do not run it against `orchestrator.db`.**
- Write, but do not run, a data-deletion script for the 58 legacy runs and their rows. It must:
  - require the server to be stopped
  - make a backup copy of the database first
  - delete only rows, never git branches or worktrees (D10)
  - print what it would delete in a `--dry-run` mode, which is the default
- **Stop here** and hand back to the owner with the ledger. Running the migration and the deletion against the real database needs the owner's explicit go-ahead.

---

## 9. Reporting back

At the end, or when you hit a stop condition, report:

- the waves completed, and the final `make test` / pyright / qualification results
- the importer count trajectory from the ledger
- lines of code removed (`git diff --stat main...legacy-removal | tail -1`)
- open questions, each phrased as one concrete product question
- anything you kept because you couldn't prove it was legacy-only
