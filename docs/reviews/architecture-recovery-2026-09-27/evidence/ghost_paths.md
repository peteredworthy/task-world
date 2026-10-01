# Ghost-path evidence report (task-world, 2026-09-27)

## 1. Parent/child oversight remnants in workflow/service.py

- `_pause_child_run`, `_cancel_child_run`, `_resolved_child_run_ids`, `_is_oversight_parent_run`, `_max_child_runs_for_parent` — grep across `src/` and `tests/` for each name finds **only the `def` line**. Zero callers anywhere in the repo.
- History: `git log -S"_is_oversight_parent_run"` shows the layer was added 2026-05-03/05-06/05-13, then explicitly gutted by `ad3f374c1 "Slice 4.2: retire the parent/child oversight layer"` (2026-06-14). The methods are dead bodies left behind by that retirement commit (it evidently didn't delete the method definitions, just their call sites).
- Classification: **ORPHANED**. Not reachable from any entry point; confirmed removed-by-design per commit message, matching project memory ("parent/child oversight deleted").
- Overlap: none needed — the routine/graph carrier replaced multi-run oversight entirely; no live equivalent exists (or is needed) for these specific methods.
- `work_mode == "oversight"` sites (separate from parent/child oversight) are **LIVE**: found in `workflow/agent/prompts.py:108,278`, `runners/agents/codex/common.py`, `runners/agents/openhands/common.py`, `runners/agents/claude_cli/agent.py`. This is a per-task prompt/tool-gating concept unrelated to the deleted parent-run oversight layer — same English word, different, still-used feature. An agent should not conflate the two.
- Plausibility of AI misreading: **Low-medium** — the method names use "child_run"/"oversight_parent_run" vocabulary that reads as architecturally significant, but a `grep` for callers immediately reveals they're unused; a careless agent skimming service.py's giant class list might still assume they're live.

## 2. `graph_runtime/prompts.py::legacy_reliable_plan_finalization_example`

- Grep for the exact name across `src/` and `tests/` returns exactly one hit: the `def` line itself (`prompts.py:2176`). No callers, no test references.
- History: `prompts.py` is heavily active (28 commits total, 18 in the last 60 days, last touched 2026-09-24), so this 183-line function is a dead body sitting inside an otherwise hot file — it did not get deleted when the file around it kept changing.
- Classification: **ORPHANED** (dead code inside a live file, not a dead file).
- Live counterpart: presumably superseded by a current (non-`legacy_`-prefixed) finalization-example prompt builder that ships in the same active file — the `legacy_` prefix plus lack of references is the strongest signal.
- Missing later fixes: since it's unreferenced, "fixes" wouldn't apply to it, but its sibling non-legacy prompt builders in the same file have received the last 18 commits' worth of changes that this function did not.
- Plausibility: **Medium** — it's a well-formed, on-topic prompt example function sitting in the main prompts module; an agent grepping for "reliable_plan" prompt examples could easily pick this one without checking for callers, especially since the surrounding file is clearly current architecture.

## 3. reliable_plan_* family

Two very different buckets — do not lump them together:

**LIVE (core graph engine, not qualification-only):**
- `src/orchestrator/graph/reliable_plan_evaluation.py`, `reliable_plan_policy.py`, `reliable_plan_amendment.py`, `reliable_plan_horizon.py`, `reliable_plan_finalization.py` are imported and used directly by `graph/compiler.py`, `graph/macros.py`, `graph/patch_validator.py`, `graph/correction_decision.py`, `graph/batch_decision.py`, `graph/commands/patches.py`, `graph/commands/schedule.py`, `graph/semantic_applicability.py`, and re-exported from `graph/__init__.py`. These implement live graph-run semantics (assignment carriers, horizon authorization, successor authority, patch validation) — this is the actual dynamic-graph plan machinery, used on every graph run, not just qualification runs.
  - History: `reliable_plan_evaluation.py` created 2026-08-28, 5 commits, last 2026-09-15 (all within 60 days) — young but hot, part of the current "reliable dynamic graph plan execution" feature (see commit `bd92cbd9e "Implement reliable dynamic graph plan execution"`).

**LIVE VIA SPECIAL CASE (qualification/scenario harness):**
- `graph_runtime/joined_reliable_plan_driver.py` (created 2026-09-15, 5 commits, last 2026-09-25), `graph_runtime/reliable_plan_qualification.py` (2 commits, created+touched 2026-08-28/09-05), `reliable_plan_qualification_fixtures.py`, `reliable_plan_scenarios.py` (8 commits, last 2026-09-25), `horizon_templates.py` (created 2026-06-16, only 2 commits in last 60 days though 7 total, last touched 2026-09-03) — these implement the qualification gate (`require_reliable_plan_qualification_for_run`, `run_reliable_plan_*_scenarios`) that gates whether a run is *permitted* to use reliable-plan authority; commit `b41090f3a "Cut graph qualification gate from ~13 minutes to ~90 seconds"` (2026-09-25) confirms this is an active, currently-optimized qualification path, not abandoned scaffolding — it runs as part of normal graph-run startup (qualification-before-authorization), not only in a standalone diagnostic command.
- Classification: **LIVE VIA SPECIAL CASE** — reachable only through the qualification/authorization step of graph-run creation, but that step itself is on the default graph path.
- Plausibility of misreading: **Low** — file names and recent, feature-titled commits make current intent fairly legible; the risk is an agent mistaking "qualification" scaffolding for test-only code because of the word "qualification," when it is actually a production gating step.

## 4. Legacy engine stack

- `workflow/engine/{engine,transitions,gates,grades,condition_evaluator,errors}.py`, `runners/executor.py` (`AgentRunnerExecutor`), `workflow/legacy_policy.py`: all **LIVE VIA SPECIAL CASE** (execution_mode="legacy").
  - `workflow/service.py` imports `WorkflowEngine`, `Clock`, `decide_actionable_task` from `workflow.engine` directly (top of file) — always loaded, executed when `run.execution_mode != "graph"`.
  - `workflow/legacy_policy.py` is surprisingly **new**: first commit `a5f1430b9` on 2026-09-25 (two days before this audit), 4 commits, all in the last 60 days, most recent 2026-09-26 (`"Complete transition decision ownership"`). Legacy mode is being actively refactored right now, not left to rot.
  - `workflow/engine/engine.py`: 14 total commits, 4 in last 60 days, **last modified today's-recent commit 2026-09-27** (`bb6f36ff6 "Close transition feedback races and ownership gaps"`) — the single most recently touched file checked in this whole audit.
  - `runners/executor.py`: 54 total commits, 6 in last 60 days, also touched by `bb6f36ff6` on 2026-09-27.
- **Legacy is still creatable**: API (`RunCreateRequest.execution_mode: ExecutionMode | None`), CLI (`orchestrator/cli/runs.py` has `--execution-mode` choice `["graph","legacy"]` with explicit help text "Pass 'legacy' to explicitly opt into the legacy executor"), and routines. Default `execution_mode` is `"graph"` (`global_config.py:50` and `resolve_execution_mode()` precedence: request > routine > configured default).
  - Routines specifying `execution_mode: legacy`: `routines/recovery-bounded-task/routine.yaml`, `routines/integration-smoke/routine.yaml`, `routines/idea-to-plan-scoped/routine.yaml`, `routines/idea-to-plan-yaml-steps/routine.yaml`, `routines/super-parent/routine.yaml`. Only `routines/dynamic-graph-feature/routine.yaml` pins `"graph"`.
- Conclusion: this whole stack is **not a ghost path** — it is a fully live, actively-maintained secondary execution mode, contrary to any assumption that "legacy" implies dead. This directly corroborates project memory ("Priority 2... test env's effective execution_mode default is graph" implies legacy is still a real, distinct path that needed careful boundary work).
- Plausibility of misreading: **High risk in the other direction** — an agent could wrongly assume "legacy" = orphaned/dead and skip or misjudge changes here; evidence says otherwise.

## 5. Pycache-only directories (no .py source)

- `src/orchestrator/{agents,cache,repos,review}/` each contain only an `__pycache__/` directory, zero `.py` files on disk.
- Deletion history:
  - `agents/`: sources deleted in `85f05cb48 "Move agents and scaffolding modules into runners sub-packages"` (2026-03-24) — final move; earlier rename `3f71050ac "Rename orchestrator/agents/ to orchestrator/runners/"` (2026-03-06).
  - `cache/`, `repos/`, `review/`: all deleted in `39ec39eb4 "Consolidate Git-related modules into git/ sub-packages"` (2026-03-24).
- Importers: `grep -rl` for `orchestrator.agents`, `orchestrator.cache`, `orchestrator.repos`, `orchestrator.review` across `src/`, `scripts/`, `tests/` returns **zero files**. Nothing imports them.
- Classification: **ORPHANED** (stale build artifacts only — `__pycache__` directories left on disk after a March 2026 refactor moved the real code to `runners/` and `git/`; these are filesystem debris, not reachable code at all since there's no `.py` to import).
- Plausibility of misreading: **Medium** — an agent doing `ls src/orchestrator/` sees directories named `agents`, `cache`, `repos`, `review` that sound exactly like core subsystems, and only discovers they're empty-of-source by listing inside or trying to `git show HEAD:src/orchestrator/agents/__init__.py` (which will fail). A quick `find -name "*.pyc"` audit is the fastest way to catch this.

## 6. Standalone "unreachable" modules

All six are genuine, intentional **compatibility re-export shims** (docstrings explicitly say so), not orphans:
- `src/orchestrator/app.py` — re-exports `SignalConsumer` from `orchestrator.workflow`; docstring points to `orchestrator.api.app.create_app` as the real implementation. No importers found in src/scripts/tests via grep, but it mirrors the top-level `orchestrator/executor.py`/`app.py` compatibility pattern (see below) — likely kept for external/ops tooling or historical `python -m orchestrator.app` invocations. **UNKNOWN/orphaned-but-intentional** — no confirmed importer in-repo.
- `src/orchestrator/executor.py` — re-exports `AgentRunnerExecutor` (`orchestrator.runners.executor`) and `SignalConsumer`. No in-repo importers found either.
- `src/orchestrator/config/loader.py` — re-exports `load_routine_from_path` from `orchestrator.config.routines.loader` "for compatibility." No importers found in-repo.
- `src/orchestrator/db/models.py` — re-exports ORM models from `orchestrator.db.orm.models`. **LIVE**: imported directly by `tests/integration/test_database.py`, referenced by name (as a string, for AST-based boundary checks) in `scripts/check_transition_ownership_boundaries.py` and `tests/unit/test_db_public_api.py`.
- `src/orchestrator/errors.py` — central `ErrorCode`/`OrchestratorError`. **LIVE**: imported by `tests/unit/test_error_integration_example.py` and `tests/unit/test_error_handling.py` (TEST ONLY within this grep, but this is a genuinely-designed base error module, likely used more broadly by domain-specific exception classes that subclass it — the grep only shows *direct* name usage, not subclassing via `from orchestrator.errors import ErrorCode` elsewhere; recommend a follow-up grep for `OrchestratorError` and `ErrorCode` broadly since 2-file test-only usage is surprising for a "central error types" module).
- `src/orchestrator/cli/server_log_collector.py` — **LIVE VIA SPECIAL CASE**: referenced by string/subprocess target in `src/orchestrator/cli/server_supervisor.py:1416` (spawned as a child process, so it won't show up as a normal Python import — this is expected and correct reachability, not orphaning).
- Top-level `/Users/peter/code/task-world/orchestrator/__init__.py` — a shim that dynamically execs `src/orchestrator/__init__.py` to let bare `python -m orchestrator...` work from repo root without installing. **LIVE VIA SPECIAL CASE**: used by `docs/reviews/transition-integration-evidence/{safety_probe,terminal_probe,behavior_probe}.py` (ad hoc review-evidence scripts) and `tests/unit/test_graph_public_exports.py` (`from orchestrator import graph as package_graph`). This is intentional dev/test ergonomics, not a ghost path.
- Plausibility: **Low** for db/models.py, errors.py, server_log_collector.py (clearly wired, easy to trace); **Medium** for app.py/executor.py/config/loader.py — an agent might see these thin shim files and either (a) wrongly treat them as the canonical implementation (docstrings prevent this if read) or (b) wrongly delete them as unused when some out-of-repo tooling or muscle-memory command may still target them.

## 7. GraphEventStore / router / service / repository "no caller" methods

For every name below, grep across `src/`, `tests/`, `scripts/` finds **exactly one occurrence total** — the `def` line itself, zero call sites anywhere:
`read_run_summaries_from_events`, `read_current_materialized_view`, `replace_run_usage_read_model`, `ensure_read_models` (graph_runtime/store.py); `build_final_invariant_blockers_response_from_projection` and its `_from_view` sibling (api/routers/graph.py); `wait_for_run_terminal`, `list_runs_by_status`, `list_runs_by_repo_and_status`, `_drop_stale_final_validation`, `_task_state_from_model` (WorkflowService); `lock_run_for_coordination`, `get_task_model` (RunRepository); `GraphDispatchExecutor._submit_callback`, `_decision_answer_rejection_count`.
- Classification: **ORPHANED** for all of these, at least at the direct-name-reference level (no dynamic dispatch found via a quick check; a deeper check for `getattr(...)`-style dynamic calls was not performed and would be needed to fully rule out reflection-based invocation, e.g. read-model registries that iterate method names).
- These read as plausible-sounding infrastructure (read-model projection helpers, run listing helpers, locking helpers) sitting inside otherwise-live files (`store.py` 58 commits/15 in last 60 days, `graph.py` router 56 commits/12 in last 60 days, `service.py` 107 commits/20 in last 60 days) — i.e., dead code accreting inside hot files, same pattern as item 2.
- Plausibility: **High** — these are the most dangerous category for an AI agent: they live in files that are unambiguously current architecture, have architecturally-correct-sounding names (`ensure_read_models`, `lock_run_for_coordination`), and sit right next to methods that genuinely are called. Only a per-symbol reference grep reveals they're dead; skimming the file would not.

## 8. Runner agents — selectable vs registered

- `config/enums.py`: `AgentRunnerType` = `OPENHANDS_LOCAL`, `OPENHANDS_DOCKER`, `CLI_SUBPROCESS`, `CODEX_SERVER`, `RETIRED`.
- `SELECTABLE_AGENT_RUNNER_TYPES` / `SELECTABLE_AGENT_RUNNER_VALUES` explicitly **exclude `RETIRED`** — only the four active types are selectable for new runs (both graph and legacy; no evidence found that runner selectability differs by execution_mode — `agent_factory.py`, `runtime/monitor.py`, `api/routers/runs.py` and `api/schemas/runs.py` all branch on `AgentRunnerType` without conditioning on execution_mode).
- `RETIRED` is a registered-but-not-selectable enum value: `api/routers/review.py:786,794` and `api/routers/runs.py:568` explicitly check `agent_runner_type == AgentRunnerType.RETIRED` to special-case already-existing runs/attempts that used it historically (matches project memory: "claude_sdk runner REMOVED 2026-07-18 ... historical values → non-selectable `retired`").
- `src/orchestrator/runners/agents/claude_sdk/` confirms this: directory contains **only `__pycache__/` `.pyc` files** (`factory.cpython-312.pyc`, `agent.cpython-312.pyc`, `__init__.cpython-312.pyc`) — no `.py` source at all, same stale-pycache pattern as item 5. The claude_sdk runner's source was deleted (per memory, commit `528b46bae`) but its compiled bytecode cache remains on disk.
- Existing runner directories with real `.py` sources today: `claude_cli/`, `codex/`, `mock/`, `openhands/`, `user_managed/` (plus the empty `claude_sdk/`).
- Classification: `claude_sdk` package = **ORPHANED** (stale pycache, matches deletion in project memory); `RETIRED` enum value = **LIVE VIA SPECIAL CASE** (kept alive only to correctly render/handle historical runs, not selectable for new ones).
- Plausibility: **Medium** — `claude_sdk/` as a bare directory name next to `codex/`, `openhands/` etc. looks like a peer runner implementation; only checking for `.py` files (not just directory existence) reveals it's dead.

---

### Summary table

| # | Candidate | Reachability | Classification |
|---|---|---|---|
| 1 | parent/child oversight methods in service.py | none | ORPHANED (dead post-retirement code) |
| 1 | `work_mode == "oversight"` sites | direct callers in prompts/runners | LIVE (different feature, same word) |
| 2 | `legacy_reliable_plan_finalization_example` | none | ORPHANED |
| 3 | reliable_plan_{evaluation,policy,amendment,horizon,finalization}.py | compiler/macros/patch_validator/etc | LIVE |
| 3 | joined_reliable_plan_driver, reliable_plan_qualification*, reliable_plan_scenarios, horizon_templates | graph-run qualification gate | LIVE VIA SPECIAL CASE |
| 4 | workflow/engine/*, runners/executor.py, workflow/legacy_policy.py | execution_mode=legacy | LIVE VIA SPECIAL CASE (actively maintained, touched today) |
| 5 | agents/, cache/, repos/, review/ (pycache only) | none | ORPHANED (build artifacts, source deleted Mar 2026) |
| 6 | app.py, executor.py, config/loader.py | none found | UNKNOWN/orphaned-but-intentional shim |
| 6 | db/models.py, errors.py | tests + tooling | LIVE / TEST-ONLY-CONFIRMED |
| 6 | cli/server_log_collector.py | subprocess target | LIVE VIA SPECIAL CASE |
| 6 | top-level orchestrator/__init__.py shim | review-evidence scripts, one test | LIVE VIA SPECIAL CASE |
| 7 | all 13 named store/router/service/repository/executor methods | none | ORPHANED |
| 8 | claude_sdk runner package | none (pycache only) | ORPHANED |
| 8 | AgentRunnerType.RETIRED | historical-run display logic only | LIVE VIA SPECIAL CASE |
