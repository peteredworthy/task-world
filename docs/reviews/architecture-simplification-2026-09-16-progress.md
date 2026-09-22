# Architecture simplification slice progress

Baseline established for slice `00` from source revision `e433cfb40` in the
current worktree (`main`). The review document was already modified before
this slice and is preserved. No application code, database, server state, or
runner configuration was changed by slice `00`.

Status values are `pending`, `in progress`, `complete`, or `blocked`.

### Current continuation state

The numbered implementation series `00` through `30` is complete. The older
handoffs below are historical evidence, not new execution instructions. The
final deferred-work and series-completion audit is recorded at the end of this
file. Known baseline failures remain documented there and in the individual
handoffs; no full-suite-green claim is made.

| Requirement | Acceptance evidence required | Status |
|---|---|---|
| R1: Ordinary checks execute without an agent decision contract | FR-14 traverses production dispatch, accepts its check result and final completion decision, and completes the run | complete |
| R2: Decision authority remains strict | Decisions group: 170 passed; final decision unit file plus FR-14: 126 passed, including added invalid controller-role cases | complete |
| R3: Acceptance proves worktree isolation | FR-14 asserts the real linked execution worktree contains the artifact and main checkout stays clean | complete |

Repair baseline: Commands group 313 passed; ten-file projection/replay closure
809 passed. The inherited 08h callback failure and twelve environment-only
failures remain recorded below; these baseline passes do not clear them.

| Slice | Status | Current owner path(s) |
|---|---|---|
| 00 | complete | `AGENTS.md`; `docs/ARCHITECTURE.md`; `.pre-commit-config.yaml`; `pyproject.toml`; `scripts/check_graph_projection_boundaries.py`; `scripts/check_module_imports.py`; `scripts/check_signal_routing.py` |
| 01 | complete | `ui/src/components/detail/taskDisplayShared.tsx`; `ui/src/components/detail/AutoVerifyResults.tsx`; `ui/src/components/detail/TaskDetailCard.tsx`; `ui/src/components/detail/InspectorPanel.tsx` |
| 02 | complete | `ui/src/components/detail/AttemptContent.tsx`; `ui/src/components/detail/TaskDetailCard.tsx`; `ui/src/components/detail/InspectorPanel.tsx` |
| 03 | complete | `ui/src/components/detail/FanOutContent.tsx`; `ui/src/components/detail/TaskDetailCard.tsx`; `ui/src/components/detail/InspectorPanel.tsx` |
| 04 | complete | `ui/src/components/detail/traceAccounting.ts`; `ui/src/components/detail/RunTraceExplorer.tsx`; `ui/src/components/detail/__tests__/traceAccounting.test.ts` |
| 05 | complete | `ui/src/components/DialogFrame.tsx`; `ui/src/components/ConfirmDialog.tsx`; `ui/src/components/detail/InspectorPanel.tsx`; `ui/src/components/dashboard/RunCard.tsx` |
| 06 | complete | `ui/src/components/dashboard/RunBoard.tsx`; `ui/src/components/dashboard/RunCard.tsx` |
| 07 | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py` |
| 08a | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py`; focused tests |
| 08b | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py`; focused tests |
| 08c | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py`; focused tests |
| 08d | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py`; focused tests |
| 08e | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; `src/orchestrator/graph/macros.py` (`create_join`); public exports and focused tests |
| 08f | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; `src/orchestrator/graph/macros.py` (`request_gate`); public exports and focused tests |
| 08g | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports; focused tests |
| 08h | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; `src/orchestrator/graph/macros.py` (`ConstructReliablePlanRegionArgs`); public exports and focused tests |
| 08i | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py`; focused tests |
| 08j | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py`; focused tests |
| 08k | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports; focused tests |
| 08l | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py`; focused tests |
| 08m | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; `src/orchestrator/graph/macros.py`; public exports in `src/orchestrator/runners/__init__.py` and `src/orchestrator/graph/__init__.py`; focused tests |
| 09 | complete | `src/orchestrator/runners/graph_tool_catalog.py`; `src/orchestrator/runners/graph_tool_routing.py`; `src/orchestrator/runners/agents/codex/common.py`; `src/orchestrator/graph_runtime/graph_mcp_tools.py`; `src/orchestrator/runners/__init__.py`; focused catalog tests |
| 10 | complete | `src/orchestrator/graph/decision_contracts.py`; `src/orchestrator/graph/decisions.py`; `src/orchestrator/graph/__init__.py`; focused identity regression |
| 11a | complete | `src/orchestrator/graph/discovery_brief.py`; `src/orchestrator/graph/decision_support.py`; `src/orchestrator/graph/decisions.py`; `tests/unit/test_initial_planning_decision.py` |
| 11b | complete | `src/orchestrator/graph/implementation_plan.py`; `src/orchestrator/graph/decisions.py`; `tests/unit/test_initial_planning_decision.py` |
| 11c | complete | `src/orchestrator/graph/batch_decision.py`; `src/orchestrator/graph/decision_support.py`; `src/orchestrator/graph/decisions.py`; `tests/unit/test_successor_amendment_decision.py` |
| 11d | complete | `src/orchestrator/graph/correction_decision.py`; `src/orchestrator/graph/decisions.py`; `src/orchestrator/graph/macros.py`; `tests/unit/test_gap_correction_decision.py` |
| 11e | complete | `src/orchestrator/graph/verification_decision.py`; `src/orchestrator/graph/decision_support.py`; `src/orchestrator/graph/decisions.py`; `tests/unit/test_graph_decisions.py` |
| 11f | complete | `src/orchestrator/graph/work_result.py`; `src/orchestrator/graph/decisions.py`; `tests/unit/test_graph_decisions.py`; `docs/ARCHITECTURE.md` |
| 12 | complete | `src/orchestrator/graph/command_types.py`; `src/orchestrator/graph/event_emission.py`; `src/orchestrator/graph/_commands.py`; `src/orchestrator/graph/commands/`; `src/orchestrator/graph/command_models.py`; public graph facade |
| 13a | complete | `src/orchestrator/graph/_commands.py`; `src/orchestrator/graph/commands/lifecycle.py` |
| 13b | complete | `src/orchestrator/graph/_commands.py`; `src/orchestrator/graph/commands/schedule.py` |
| 13c | complete | `src/orchestrator/graph/commands/records.py`; `src/orchestrator/graph/commands/final_gate_policy.py`; `_commands.py` join/final-gate bodies and aliases removed; FR-14 acceptance passes after decision applicability and fixture repairs |
| 13d | complete | `src/orchestrator/graph/_commands.py`; `src/orchestrator/graph/commands/records.py`; `src/orchestrator/graph/recovery_policy.py` |
| 13e | complete | `src/orchestrator/graph/_commands.py`; `src/orchestrator/graph/commands/callbacks.py`; schedule/boundary caller imports |
| 13f | complete | `src/orchestrator/graph/commands/callbacks.py`; `src/orchestrator/graph/commands/boundary.py`; `_commands.py` cleanup; projection replay retention |
| 13g | complete | `src/orchestrator/graph/commands/patches.py`; command registry and boundary/callback callers |
| 14a | complete | `src/orchestrator/graph/commands/schedule.py`; removed `src/orchestrator/graph/_commands.py`; ownership tests/docs |
| 14b | complete | `src/orchestrator/graph/commands/`; `src/orchestrator/graph/command_models.py`; command registry |
| 15a | complete | `src/orchestrator/api/schemas/graph.py`; `src/orchestrator/api/schemas/__init__.py`; `src/orchestrator/api/routers/graph.py` |
| 15b | complete | `src/orchestrator/graph/region_presentation.py`; `src/orchestrator/api/routers/graph.py`; `src/orchestrator/graph_runtime/store.py` |
| 16a | complete | `src/orchestrator/api/presenters/graph.py`; `src/orchestrator/api/routers/graph.py`; topology/region presenter tests |
| 16b | complete | `src/orchestrator/api/presenters/graph.py`; `src/orchestrator/api/presenters/__init__.py`; `src/orchestrator/api/routers/graph.py`; `src/orchestrator/api/__init__.py`; scheduler/decision presenter tests |
| 16c | complete | `src/orchestrator/api/presenters/node_evidence.py`; `src/orchestrator/api/routers/graph.py` |
| 16d | complete | `src/orchestrator/api/presenters/health_patch.py`; `src/orchestrator/api/routers/graph.py` |
| 17a | complete | `src/orchestrator/graph_runtime/node_detail_readers.py`; `src/orchestrator/graph_runtime/store.py`; runtime exports |
| 17b | complete | `src/orchestrator/graph_runtime/health_evidence_readers.py`; `src/orchestrator/graph_runtime/store.py`; runtime exports |
| 17c | complete | `src/orchestrator/graph_runtime/archival_readers.py`; `src/orchestrator/graph_runtime/store.py`; runtime exports |
| 17d | complete | `src/orchestrator/graph_runtime/file_state_readers.py`; `src/orchestrator/graph_runtime/store.py`; runtime exports |
| 18a | complete | `src/orchestrator/graph_runtime/store.py`; event-summary/artifact-reference writers |
| 18b | complete | `src/orchestrator/graph_runtime/store.py`; `src/orchestrator/graph_runtime/maintained_writers.py`; node-detail writer port and rollback coverage |
| 18c | complete | `src/orchestrator/graph_runtime/store.py`; `src/orchestrator/graph_runtime/maintained_writers.py`; checkpoint/bounded-snapshot writer port and rollback coverage |
| 18d | complete | `src/orchestrator/graph_runtime/store.py`; `src/orchestrator/graph_runtime/maintained_writers.py`; usage/archival writer ports and rollback coverage |
| 19 | complete | `src/orchestrator/graph_runtime/process_ownership.py`; dispatch process-ownership facade and lifecycle helpers |
| 20 | complete | `src/orchestrator/graph_runtime/check_execution.py`; `src/orchestrator/graph_runtime/dispatch.py`; public runtime exports; focused check-execution coverage |
| 21 | complete | `src/orchestrator/graph_runtime/dispatch.py`; `_AgentExecutionSession`; focused execution-isolation and callback-cleanup coverage |
| 22 | complete | `src/orchestrator/graph_runtime/decision_submission.py`; decision-v1 submission path |
| 23 | complete | `src/orchestrator/graph_runtime/general_submission.py`; general/advisory submission paths |
| 24 | complete | `src/orchestrator/graph_runtime/completion.py`; completion/recovery coordination |
| 25a | complete | `src/orchestrator/graph_runtime/snapshot_publication.py`; outbox-owned snapshot publication effect |
| 25b | complete | `src/orchestrator/graph_runtime/snapshot_cleanup.py`; outbox-owned snapshot and managed-snapshot cleanup effects |
| 25c | complete | `src/orchestrator/graph_runtime/runner_recovery.py`; runner recovery restoration effect |
| 26 | complete | `src/orchestrator/graph/patch_validator.py`; `src/orchestrator/graph/reliable_plan_policy.py`; ordered semantic policy coordination |
| 27a | complete | `src/orchestrator/graph/reliable_plan_horizon.py`; reliable-plan horizon constructor |
| 27b | complete | `src/orchestrator/graph/reliable_plan_amendment.py`; amendment/correction constructors |
| 27c | complete | `src/orchestrator/graph/reliable_plan_finalization.py`; finalization constructor |
| 28 | complete | `src/orchestrator/graph_runtime/reliable_plan_qualification_fixtures.py`; `src/orchestrator/graph_runtime/reliable_plan_scenarios.py`; `src/orchestrator/graph_runtime/joined_reliable_plan_driver.py` |
| 29 | complete | `src/orchestrator/config/path_validation.py`; `src/orchestrator/config/models.py`; `src/orchestrator/config/__init__.py`; `src/orchestrator/graph/cache_authority.py` |
| 30 | complete | `docs/reviews/architecture-simplification-2026-09-16-legacy-engine-decision.md`; `docs/reviews/architecture-simplification-2026-09-16-progress.md` |

## Slice 00 handoff

Slice ID and title: `00 — Establish the implementation baseline`

Status and source revision/worktree: complete; `e433cfb40`, current `main`
worktree. No earlier architecture-simplification slice is recorded as
complete in this worktree.

Old owner -> new owner (symbols and paths): no application move; baseline
ownership remains unchanged.

Production callers migrated; old bodies/aliases removed: none; not in scope.

Compatibility exports retained, with callers/reason: none changed; public
imports and compatibility facades remain untouched.

Evidence: read `AGENTS.md`, `docs/ARCHITECTURE.md`, `.pre-commit-config.yaml`,
`pyproject.toml`, and the three boundary/routing scripts. `uv` 0.11.27,
Node 26.7.0, and npm 11.19.0 are available; `uv.lock`, `ui/package-lock.json`,
and `ui/node_modules` are present. `vitest`, `eslint`, and `tsc` binaries are
present, and `npm --prefix ui ls --depth=0 --parseable` exits 0. These focused
baseline checks all pass:

* `uv run python scripts/check_graph_projection_boundaries.py`
* `uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/controller.py src/orchestrator/api/routers/graph.py src/orchestrator/runners/agents/codex/common.py`
* `uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/dispatch.py src/orchestrator/workflow/signals/consumer.py src/orchestrator/api/routers/graph.py`

No broad application test suite was run because this is a documentation-only
baseline slice and its card explicitly says no broad baseline is required.

Supported import rule: external callers use the public `__init__.py` facade of
one of the ten AGENTS modules (`api`, `cli`, `config`, `db`, `envfiles`,
`git`, `graph`, `runners`, `state`, `workflow`); same-module code may use
submodules, and missing public symbols must be exported rather than reached
through a private subpackage.

Current enforcement/documentation gaps:

1. `scripts/check_module_imports.py` recognizes only nine modules and omits
   `graph`; it detects only imports that cross into a subpackage directory,
   permits root-level module imports, and does not verify that a symbol is
   actually exported by the public facade. It also contains three explicit
   test-only subpackage exceptions.
2. `scripts/check_signal_routing.py` scans only the Python paths passed to it,
   and permits line-level `# noqa: signal-routing` suppression. Pre-commit
   therefore enforces it on changed Python files, not as a repository-wide
   proof.
3. The projection checker enforces the five approved physical storage readers
   and passed its full-project check. This boundary must not be widened by
   later slices.
4. `docs/ARCHITECTURE.md` still describes nine canonical modules, while
   AGENTS names ten and the source also contains `artifacts` and
   `graph_runtime`; the guide also describes the root executor shim as removed
   even though `src/orchestrator/executor.py` exists. This is recorded for a
   separate documentation/enforcement migration, not changed here.
5. `pyright` is configured for `src` and excludes `scripts`, `tests`, and
   `ui`. The UI pre-commit checks are conditional on `ui/node_modules`, which
   is available in this worktree.

Unresolved failures or blocked decisions: none for slice `00`. The import-rule
discrepancy is intentionally unresolved and must not be expanded into a
repository-wide rewrite during later extraction slices.

Next slice ID and any path changes it needs: `01 — Share exact task-display
duplicates`. Inspect the current `TaskDetailCard.tsx` and `InspectorPanel.tsx`
implementations and their tests; no path changes are known.

## Slice 01 handoff

Slice ID and title: `01 — Share exact task-display duplicates`

Status and source revision/worktree: complete; source revision `e433cfb40` on
the current `main` worktree, with the implementation uncommitted. The review
document's pre-existing modification is preserved.

Old owner -> new owner (symbols and paths):

* `formatAgentRunnerType`, `isScriptAttempt`, `getAgentRunnerDisplayName`, and
  `filenameFromPath` moved from duplicate local definitions in
  `TaskDetailCard.tsx` and `InspectorPanel.tsx` to
  `ui/src/components/detail/taskDisplayShared.tsx`.
* `AutoVerifyResults` moved from duplicate local definitions in both shells to
  `ui/src/components/detail/AutoVerifyResults.tsx`.

Production callers migrated; old bodies/aliases removed: both
`TaskDetailCard.tsx` and `InspectorPanel.tsx` import and use the shared owners;
all five old local bodies were deleted. Attempt loading, expansion, grades,
fan-out behavior, and shell-specific layout remain local and unchanged.

Compatibility exports retained, with callers/reason: none. These were private
component-local definitions, so no public compatibility export was required.

Evidence: the required UI checks passed after the move:

* `npm --prefix ui run test` — 58 files passed, 477 tests passed.
* `npm --prefix ui run lint` — passed.
* `npm --prefix ui run typecheck` — passed.
* `git diff --check` — passed.
* `rg` confirms exactly one definition of each shared symbol, in the new
  shared owner modules.

The same UI checks also passed before editing as the focused baseline. The
shared component preserves the existing runner labels, script detection,
empty auto-verify container, pass/fail details, and filename rendering by
moving the existing bodies without behavior changes.

Unresolved failures or blocked decisions: none.

Next slice ID and any path changes it needs: `02 — Share attempt grades and
prompt content`. Reuse the shared display modules from this slice; inspect the
remaining `AttemptGrades`, `PromptBlock`, `AttemptCard`, and
`InspectorAttemptCard` bodies before editing. No other path changes are known.

## Slice 02 handoff

Slice ID and title: `02 — Share attempt grades and prompt content`

Status and source revision/worktree: complete; working tree based on source
revision `e433cfb40` on `main`, with slices `01` and `02` uncommitted. The
review document's pre-existing modification is preserved.

Old owner -> new owner (symbols and paths):

* `PromptBlock` moved from both `TaskDetailCard.tsx` and `InspectorPanel.tsx`
  to `ui/src/components/detail/AttemptContent.tsx`, with an explicit typed
  `card`/`inspector` density for the existing shell spacing.
* `AttemptGrades` moved from both shells to `AttemptContent.tsx`.
* The shared expanded attempt body (error, grades, auto-verify results, and a
  typed shell-content slot) moved to `AttemptBody` in `AttemptContent.tsx`.
* Verifier feedback moved to `AttemptVerifierFeedback` in the same module.

Production callers migrated; old bodies/aliases removed: both shells import
the shared owners. `TaskDetailCard` retains its disclosure state, lazy prompt
query, inline logs/prompt panels, and script-specific feedback behavior.
`InspectorPanel` retains its compact attempt layout, log/prompt modal state,
and modal prompt loading behavior. No old grade or prompt implementations
remain.

Compatibility exports retained, with callers/reason: none. The moved symbols
were private component-local definitions; `AttemptContent.tsx` is the sole
implementation owner.

Evidence: the required UI checks pass:

* Baseline before editing: `npm --prefix ui run test` — 58 files passed, 477
  tests passed; `npm --prefix ui run lint` — passed; `npm --prefix ui run
  typecheck` — passed.
* After editing: `npm --prefix ui run test` — 58 files passed, 477 tests
  passed; `npm --prefix ui run lint` — passed; `npm --prefix ui run typecheck`
  — passed.
* `git diff --check` — passed.
* `rg` confirms exactly one definition each for `PromptBlock` and
  `AttemptGrades`, both in `AttemptContent.tsx`; both shells render through
  `AttemptBody` and `AttemptVerifierFeedback`.

The existing 477-test UI suite covers the production shells' grade, prompt,
missing-data, auto-verify, and interaction behavior. No new test was added
because this slice moved existing behavior and the current coverage already
exercises those paths.

Unresolved failures or blocked decisions: none.

Next slice ID and any path changes it needs: `03 — Share fan-out content`.
Inspect the current `FanOutChildrenSection`/`FanOutChildRow` and inspector
fan-out counterparts. Preserve each shell's child navigation and lazy child
detail query while consolidating only the common child status/content.

## Slice 03 handoff

Slice ID and title: `03 — Share fan-out content`

Status and source revision/worktree: complete; source revision `e433cfb40` on
the current `main` worktree, with slices `01`–`03` uncommitted. The review
document's pre-existing modification is preserved.

Old owner -> new owner (symbols and paths):

* Fan-out progress completion/failure summary moved from both shell-local
  sections to `FanOutProgressSummary` in
  `ui/src/components/detail/FanOutContent.tsx`.
* The duplicated child header/status layout, filename selection, attempt
  count, disclosure affordance, and input/output/history metadata moved to
  `FanOutChildHeader` and `FanOutChildMetadata` in the same module.
* `FanOutChildDensity` keeps the existing card and inspector spacing as an
  explicit typed presentation difference; status indicators remain supplied
  by each shell so the card keeps its icon plus badge while the inspector
  keeps its badge-only treatment.

Production callers migrated; old bodies/aliases removed: both
`TaskDetailCard.tsx` and `InspectorPanel.tsx` import the shared fan-out
content. Their `expandedChildId` state, `useTask` lazy query, loading/empty
handling, child attempt rendering, and shell-specific selection remain local.
The duplicated progress counts, child header markup, and metadata bodies were
removed from both shells.

Compatibility exports retained, with callers/reason: none. The moved symbols
were private component-local implementations; `FanOutContent.tsx` is the sole
shared owner.

Evidence: the behavior and UI checks pass:

* Baseline before editing: `npm --prefix ui run test` — 58 files passed, 477
  tests passed; `npm --prefix ui run lint` — passed; `npm --prefix ui run
  typecheck` — passed.
* `npm run test -- src/components/detail/__tests__/FanOutContent.test.tsx`
  from `ui/` — 1 file passed, 3 tests passed.
* After editing: `npm run test` from `ui/` — 59 files passed, 480 tests
  passed; `npm run lint` — passed; `npm run typecheck` — passed.
* `git diff --check` — passed. `rg` confirms the shared progress/header/
  metadata implementations occur only in `FanOutContent.tsx`; shell-local
  code retains only selection, lazy detail loading, and shell-specific child
  content.

The new tests assert completed/failed progress counts, detail-input filename
selection, attempt count and disclosure callbacks, and populated input,
output, and synthetic-history metadata. Existing shell code paths preserve
loading, no-attempt, failed, and populated child displays without changing
their data or query conditions.

Unresolved failures or blocked decisions: none. An initial targeted command
run from the repository root scanned nested worktrees and failed before the
new module existed; it was stopped, the command was corrected to run from
`ui/`, and no generated cache change remains.

Next slice ID and any path changes it needs: `04 — Extract trace accounting`.
Inspect `ui/src/components/detail/RunTraceExplorer.tsx`; keep viewport state,
selection, hierarchy, and layout in that shell while moving only pure token
accounting and `prepareTrace` into a local typed module.

## Slice 04 handoff

Slice ID and title: `04 — Extract trace accounting`

Status and source revision/worktree: complete; current `main` worktree with
slices `01`–`04` uncommitted. The review document's pre-existing modification
and the prior slice changes are preserved.

Old owner -> new owner (symbols and paths):

* `AccountingMode`, `TokenBreakdown`, `TraceBlock`, `TraceRow`, and
  `PreparedTrace` moved from `RunTraceExplorer.tsx` to the typed local module
  `ui/src/components/detail/traceAccounting.ts`.
* Pure metric/token helpers, tool/result pairing, attempt duration lookup, and
  `prepareTrace` moved to the same module. The module is now the sole owner of
  trace accounting and prepared-row construction.

Production callers migrated; old bodies/aliases removed: `RunTraceExplorer`
imports the moved types and functions. Viewport scroll state, zoom, selection,
hierarchy grouping, details loading, and all layout/rendering remain in the
shell. No old accounting or `prepareTrace` implementations remain there.

Compatibility exports retained, with callers/reason: none. The new module's
exports are local to the detail feature; no public compatibility facade was
needed.

Evidence: focused and required UI checks pass:

* Pre-edit baseline: `npm --prefix ui run test` — 59 files passed, 480 tests;
  `npm --prefix ui run lint` — passed; `npm --prefix ui run typecheck` —
  passed.
* `npm run test -- src/components/detail/__tests__/traceAccounting.test.ts`
  from `ui/` — 1 file passed, 3 tests passed.
* `npm run test` from `ui/` — 60 files passed, 483 tests passed.
* `npm run lint` and `npm run typecheck` from `ui/` — passed.
* Focused `npx eslint` and `npx tsc -b` for the moved module, shell, and new
  tests — passed.
* `git diff --check` — passed. `rg` confirms the moved accounting helpers and
  `prepareTrace` are defined only in `traceAccounting.ts`.

The new tests pin metric totals and labels, request-mode sharing, tool-result
pairing, context-mode cache accounting, delta estimates, missing metrics, and
the estimated flag without changing the existing accounting formulas.

Unresolved failures or blocked decisions: none.

Next slice ID and any path changes it needs: `05 — Extract the common dialog
frame`. Inspect `ConfirmDialog.tsx`, `InspectorModal` in `InspectorPanel.tsx`,
and the RunCard revert modal; keep focus policy, pending state, sizes, titles,
bodies, and action footers at their existing callers.

## Slice 05 handoff

Slice ID and title: `05 — Extract the common dialog frame`

Status and source revision/worktree: complete; current `main` worktree with
slices `01`–`05` uncommitted. The review document, architecture document, and
prior slice files remain in the worktree as pre-existing or earlier-slice
changes.

Old owner -> new owner (symbols and paths):

* Shared overlay, focus-trap, Escape, backdrop, and body-scroll behavior moved
  from `ConfirmDialog.tsx` and the private `InspectorModal` implementation to
  `ui/src/components/DialogFrame.tsx`.
* `ConfirmDialog` remains the owner of its title/message/action content and
  passes its Cancel button as the initial-focus target.
* `InspectorModal` remains the owner of its header, close button, size, and
  scrollable body; it now renders through `DialogFrame`.
* `RevertStepModal` in `RunCard.tsx` now renders through `DialogFrame`, while
  retaining its reason field, pending button states, and action-specific
  footer. Escape dismissal is explicitly disabled to preserve its prior
  behavior; backdrop dismissal remains enabled.

Production callers migrated; old bodies/aliases removed: `ConfirmDialog`, both
`InspectorModal` instances, and `RevertStepModal` use the single
`DialogFrame` implementation. The previous frame mechanics were removed from
the first two consumers and the revert modal's duplicate overlay wrapper was
removed. The unrelated RunCard action-menu Escape listener remains local.

Compatibility exports retained, with callers/reason: `ConfirmDialog` keeps its
existing export and all existing callers remain unchanged. `DialogFrame` is a
new local UI owner with no public compatibility alias required.

Evidence: focused UI interaction coverage in
`ui/src/components/__tests__/DialogFrame.test.tsx` verifies Cancel/confirm,
Escape, backdrop versus content clicks, initial focus, Tab wrapping, caller-
controlled Escape policy, and body-scroll restoration on unmount. Checks pass:

* Baseline before editing: `npm --prefix ui run test` — 60 files, 483 tests;
  `npm --prefix ui run lint` — passed; `npm --prefix ui run typecheck` — passed.
* After editing: `npm --prefix ui run test` — 61 files, 488 tests;
  `npm --prefix ui run lint` — passed; `npm --prefix ui run typecheck` —
  passed.
* `git diff --check` — passed.
* `rg` inspection confirms the shared frame is the only owner of dialog
  `keydown`, body-overflow, focus-trap, and role/frame mechanics for these
  three consumers; the remaining RunCard Escape handler belongs to its action
  menu.

Unresolved failures or blocked decisions: none. Other repository modals were
intentionally not migrated; this slice covers only the three assigned
consumers.

Next slice ID and any path changes it needs: `06 — Extract the RunCard board`.
It should reuse `DialogFrame` for any board-adjacent confirmation surface and
leave RunCard's run selection, summary, contextual actions, and data ownership
in place.

## Slice 06 handoff

Slice ID and title: `06 — Extract the RunCard board`

Status and source revision/worktree: complete; current `main` worktree with
slices `01`–`06` uncommitted. The review document, architecture document, and
prior slice files remain in the worktree as pre-existing or earlier-slice
changes.

Old owner -> new owner (symbols and paths):

* The expanded RunCard board's `TaskCard`, `StepColumn`, and `RevertStepModal`
  moved from `ui/src/components/dashboard/RunCard.tsx` to the new
  `ui/src/components/dashboard/RunBoard.tsx`.
* `RunBoard` owns the expanded step-column layout and receives only the run ID,
  steps, current-step index, and task-selection callback from `RunCard`.

Production callers migrated; old bodies/aliases removed: `ExpandedView` now
renders `RunBoard`; `RunCard.tsx` no longer defines or imports the moved board
implementation. The collapsed `StepTimeline` path, run selection, summary,
contextual actions, footer actions, and data ownership remain in `RunCard`.
Task selection, step ordering, pending-action links, attempt summaries, graph /
legacy status styling, and the existing revert dialog behavior are unchanged.

Compatibility exports retained, with callers/reason: `RunCard` keeps its
existing export and prop contract. `RunBoard` is a new feature-local export;
the moved private components do not retain compatibility aliases.

Evidence: the required UI checks pass:

* Baseline before editing: `npm --prefix ui run test` — 61 files passed, 488
  tests passed; `npm --prefix ui run lint` — passed; `npm --prefix ui run
  typecheck` — passed.
* After editing: `npm --prefix ui run test` — 61 files passed, 488 tests
  passed; `npm --prefix ui run lint` — passed; `npm --prefix ui run typecheck`
  — passed.
* `git diff --check` — passed.
* `rg` confirms `RunBoard` is the production board caller and the moved
  `TaskCard`, `StepColumn`, and `RevertStepModal` definitions exist only in
  `RunBoard.tsx`.
* `ui/src/components/dashboard/__tests__/StepTimeline.test.tsx` remains in
  the passing UI suite, preserving collapsed timeline coverage. No new test
  was added because this slice moved the existing board behavior without
  changing its public interaction contract.

Unresolved failures or blocked decisions: none.

Next slice ID and any path changes it needs: `07 — Prove the tool catalog with
one tool`. No UI path changes are required by the next slice.

## Slice 07 handoff

Slice ID and title: `07 — Prove the tool catalog with one tool`

Status and source revision/worktree: complete; current `main` worktree based on
source revision `e433cfb40`, with slices `01`–`07` uncommitted. The review
document, architecture document, and earlier UI slice changes remain in the
worktree and were preserved.

Old owner -> new owner (symbols and paths):

* `CreateWorkRegionArgs` is now a public graph contract exported from
  `orchestrator.graph`.
* The new immutable `GraphToolSpec` and `CREATE_WORK_REGION_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` own the shared tool name,
  description, flat patch envelope schema, macro-argument schema, and
  validation boundary.
* Codex dynamic catalog construction in
  `src/orchestrator/runners/agents/codex/common.py` consumes the catalog spec;
  its duplicated `create_work_region` schema was removed.
* The FastMCP graph adapter consumes the same spec through `_CatalogFastMCP`;
  its duplicated function signature and conditional argument construction were
  removed while the existing router remains the invocation owner.

Production callers migrated; old bodies/aliases removed: Codex dynamic tool
advertising and the actual FastMCP `create_work_region` registration both use
the shared spec. The existing `route_graph_tool_call` authorization and
`normalize_macro_tool_payload` behavior remain unchanged. `submission.py` and
the submit schemas were not moved.

Compatibility exports retained, with callers/reason: `CreateWorkRegionArgs` is
exported from `orchestrator.graph` for the runner catalog, and
`GraphToolSpec`/`CREATE_WORK_REGION_TOOL` are exported from `orchestrator.runners`
for the graph-runtime adapter. Existing runner, tool, and payload names remain
unchanged.

Evidence: the old schemas and invocation behavior were captured before editing;
the new tests assert the corrected public required-field contract, forbidden
extra fields, omitted versus explicit-null macro arguments, allowlist-based
non-exposure, and the unchanged MCP text/result envelope. Checks pass:

* `uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 183 passed.
* `uv run ruff check` on all changed Python files — passed.
* `uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `uv run python scripts/check_module_imports.py` on changed Python paths — passed.
* `uv run python scripts/check_signal_routing.py` on changed runtime/runner paths — passed.
* `git diff --check` — passed.

Unresolved failures or blocked decisions: none. The catalog currently contains
only the pilot tool by design; remaining graph tools are deferred to `08a`–`08m`.

Next slice ID and any path changes it needs: `08a — Migrate
create_corrective_region`. Reuse `GraphToolSpec` and `_CatalogFastMCP`; add the
public `CreateCorrectiveRegionArgs` contract to the catalog and preserve its
gap-planner authorization and corrective evidence requirements.

## Slice 08a handoff

Slice ID and title: `08a — Migrate create_corrective_region`

Status and source revision/worktree: complete; current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84` on `main`, with
slices `01`–`08a` and the review/progress changes uncommitted. Unrelated prior
UI and documentation changes were preserved.

Old owner -> new owner (symbols and paths):

* The existing public `CreateCorrectiveRegionArgs` graph contract remains the
  domain/validation owner and is now exported from `orchestrator.graph`.
* New immutable `CREATE_CORRECTIVE_REGION_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` owns the shared tool name,
  description, complete corrective argument schema, and validation boundary.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec. `graph/macros.py` remains the sole owner of corrective
  macro expansion and semantic policy.

Production callers migrated; old bodies/aliases removed: the duplicated
Codex `create_corrective_region` schema and the old FastMCP function/signature
and conditional argument construction were deleted. Both adapters now route
the complete corrective inputs through `GraphToolSpec`, while existing
gap-planner authorization, canonical ordering, normalization, callback/result
envelopes, and the intentional provider adapter boundaries remain unchanged.
`submission.py` and unrelated tools were not changed.

Compatibility exports retained, with callers/reason: `CreateCorrectiveRegionArgs`
is publicly exported from `orchestrator.graph`; `CREATE_CORRECTIVE_REGION_TOOL`
is publicly exported from `orchestrator.runners` for both runner adapters;
existing tool names and routing exports remain unchanged. No compatibility
alias for the removed duplicated schemas or FastMCP function was needed.

Evidence: current advertised Codex/MCP schemas and pre-edit invocation
behavior were captured before editing; the pre-edit Tools group passed 183
tests, including the old MCP path's omission of corrective evidence. New
regressions assert schema parity, complete failed-verification/check and
classified-gap inputs, accepted-region snapshot input, omitted versus explicit
null preservation, missing-evidence rejection, gap-planner exposure, and
unauthorized non-exposure. Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 186 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` with the required environment permissions — 6,474 passed, 5 skipped.
* `git diff --check` — passed.

Unresolved failures or blocked decisions: none. The first sandboxed default
suite attempt reported 12 environment-permission/network failures unrelated to
this slice; the authorized rerun with loopback, process-group, isolated-git,
and dependency-resolution permissions passed completely.

Next slice ID and any path changes it needs: `08b — Migrate attach_verifier`.
Reuse `GraphToolSpec` and `_CatalogFastMCP`; add the public
`AttachVerifierArgs` catalog contract and preserve optional verifier
configuration. Do not alter `08c` or later tools in that task.

## Slice 08b handoff

Slice ID and title: `08b — Migrate attach_verifier`

Status and source revision/worktree: complete; current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84` on `main`, with
slices `01`–`08b` and the review/progress changes uncommitted. Unrelated prior
UI and documentation changes were preserved.

Old owner -> new owner (symbols and paths):

* The existing `AttachVerifierArgs` graph contract remains the
  domain/validation owner in `src/orchestrator/graph/macros.py` and is now
  exported from `orchestrator.graph`.
* New immutable `ATTACH_VERIFIER_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` owns the shared tool name,
  description, complete optional verifier-configuration schema, and validation
  boundary.
* Codex dynamic metadata in `src/orchestrator/runners/agents/codex/common.py`
  and graph FastMCP registration in
  `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume that catalog
  spec. `graph/macros.py` remains the sole owner of verifier macro expansion,
  default IDs, and semantic policy.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`attach_verifier` schema and the old FastMCP function/signature and conditional
argument construction were deleted. Both adapters now route the complete
optional verifier configuration through `GraphToolSpec`, preserving existing
authorization and planner-tool order, macro normalization, omitted-versus-null
behavior, and callback/result/error envelopes. The catalog supplies the shared
input contract; the MCP text-plus-result response and wrapped `ToolError`
remain its intentional adapter-specific envelope. `submission.py` and all
08c/later tools were not changed.

Compatibility exports retained, with callers/reason: `AttachVerifierArgs` is
publicly exported from `orchestrator.graph`; `ATTACH_VERIFIER_TOOL` is publicly
exported from `orchestrator.runners` for both runner adapters; existing tool
names and routing exports remain unchanged. No compatibility alias for the
removed duplicated schema or FastMCP function was needed.

Evidence: pre-edit Codex/MCP schemas and actual MCP invocation behavior were
captured before editing; the pre-edit Tools group passed 186 tests. New
regressions assert the public optional verifier contract, removal of the
obsolete `candidate_id`, Codex and MCP normalization, omitted versus explicit
null preservation, schema parity, authorization, and MCP result/error
envelopes. Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 190 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `make test` with the required process-group, loopback, dependency-resolution, and isolated-git permissions — 6,478 passed, 5 skipped.
* `git diff --check` — passed.

Unresolved failures or blocked decisions: none. The first sandboxed default
suite attempt reported 12 environment-permission/network failures unrelated to
this slice; the authorized rerun with the required environment permissions
passed completely. No later slice was touched.

Next slice ID and any path changes it needs: `08c — Migrate attach_check`.
Keep `AttachVerifierArgs` and `ATTACH_VERIFIER_TOOL` as the established
catalog pattern; migrate only `attach_check` in the two adapters and its public
contract when the next slice begins. Do not alter `08d` or later tools in that
task.

## Slice 08c handoff

Slice ID and title: `08c — Migrate attach_check`

Status and source revision/worktree: complete; current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84` on `main`, with
slices `01`–`08c` and the review/progress changes uncommitted. Unrelated prior
UI, documentation, and 08a/08b changes were preserved.

Old owner -> new owner (symbols and paths):

* The existing public `AttachCheckArgs` graph contract remains the
  domain/validation owner in `src/orchestrator/graph/macros.py` and is now
  exported from `orchestrator.graph`.
* New immutable `ATTACH_CHECK_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` owns the shared tool name,
  description, complete check argument schema, and validation boundary.
* Codex dynamic metadata in `src/orchestrator/runners/agents/codex/common.py`
  and graph FastMCP registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py`
  consume that catalog spec. `graph/macros.py` remains the sole owner of check
  expansion, default IDs, command requirements, and semantic policy.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`attach_check` schema and the old FastMCP function/signature and conditional
argument construction were deleted. Both adapters now route the complete check
inputs through `GraphToolSpec`, preserving the existing authorization and
planner-tool order, macro normalization, omitted-versus-null behavior, and
callback/result/error envelopes. The MCP text-plus-result response and wrapped
`ToolError` remain its intentional adapter-specific envelope. `submission.py`
and 08d/later tools were not changed.

Compatibility exports retained, with callers/reason: `AttachCheckArgs` is
publicly exported from `orchestrator.graph`; `ATTACH_CHECK_TOOL` is publicly
exported from `orchestrator.runners` for both runner adapters; existing tool
names and routing exports remain unchanged. No compatibility alias for the
removed duplicated schema or FastMCP function was needed.

Evidence: current advertised Codex/MCP schemas and pre-edit invocation
behavior were captured before editing; the pre-edit Tools group passed 190
tests. New regressions assert the complete public check contract, defaulted
`check_id`, check argument fields, Codex/MCP schema equality, omitted versus
explicit-null preservation, command-definition routing, extra-field rejection,
allowlist non-exposure, and MCP result/error envelopes. Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 193 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` with the required process-group, loopback, dependency-resolution, and isolated-Git permissions — 6,481 passed, 5 skipped.
* `git diff --check` — passed.

Unresolved failures or blocked decisions: none. The first sandboxed default
suite attempt reported 12 environment-permission/network failures unrelated to
this slice; the authorized rerun with the required permissions passed
completely. No later slice was touched.

Next slice ID and any path changes it needs: `08d — Migrate
create_gap_planner`. Reuse `GraphToolSpec`, `_CatalogFastMCP`, and the public
graph-argument export pattern; migrate only `create_gap_planner` in the two
adapters and preserve its role and input bindings. Do not alter `08e` or later
tools in that task.

## Slice 08d handoff

Slice ID and title: `08d — Migrate create_gap_planner`

Status and source revision/worktree: complete; source revision
`e433cfb406d2e34649fe3314b24318850efa7e84` on the current `main` worktree,
with slices `01`–`08d` and the review/progress changes uncommitted. Existing
UI, documentation, and 08a–08c changes were preserved; no later slice was
touched.

Old owner -> new owner (symbols and paths):

* The existing public `CreateGapPlannerArgs` graph contract remains the
  domain/validation owner in `src/orchestrator/graph/macros.py` and is now
  exported from `orchestrator.graph`.
* New immutable `CREATE_GAP_PLANNER_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` owns the shared tool name,
  description, complete role/input-binding argument schema, and validation
  boundary.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec. `graph/macros.py` remains the sole owner of gap-planner
  expansion, the `gap_planner` role, evidence-edge defaults, and semantic
  policy.

Production callers migrated; old bodies/aliases removed: the duplicated
Codex `create_gap_planner` schema was removed from `planner_macro_specs`, and
the old FastMCP function/signature and conditional argument construction were
deleted. Both adapters now route the complete catalog inputs through the
existing graph router, preserving planner-tool order, allowlist authorization,
normalization, omitted-versus-null macro arguments, and the MCP result/error
envelopes. `submission.py`, unrelated tools, and 08e+ tools were not changed.

Compatibility exports retained, with callers/reason: `CreateGapPlannerArgs` is
publicly exported from `orchestrator.graph`; `CREATE_GAP_PLANNER_TOOL` is
publicly exported from `orchestrator.runners` for both runner adapters.
Existing tool names and routing exports remain unchanged. No compatibility
alias for the removed duplicated schema or FastMCP function was needed.

Evidence: current pre-edit advertised Codex/MCP schemas and actual MCP
invocation behavior were captured before editing. The pre-edit Tools group
passed 193 tests. New regressions assert the complete role/input-binding
contract, Codex/MCP schema equality, omitted versus explicit-null preservation,
MCP result/error envelopes, extra-field rejection, and allowlist
non-exposure. Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — 149 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 196 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* Initial sandboxed `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,472 passed, 5 skipped, 12 environment-permission/network failures in unrelated supervisor, submission-gate, and diagnostic-CLI tests.
* Authorized `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` rerun with required loopback, process-group, dependency-resolution, and isolated-Git permissions — 6,484 passed, 5 skipped.
* `git diff --check` — passed.

Unresolved failures or blocked decisions: none. The initial sandbox-only
failures were eliminated by the authorized environment rerun and did not
involve 08d code.

Next slice ID and any path changes it needs: `08e — Migrate create_join`.
Reuse `GraphToolSpec`, `_CatalogFastMCP`, and the public graph-argument export
pattern; migrate only `create_join` in the two adapters and preserve its join
inputs and ordering. Do not alter 08f or later tools in that task.

## Slice 08e handoff

Slice ID and title: `08e — Migrate create_join`

Status and source revision/worktree: complete; current `main` worktree based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices `01`–`08e`
and the review/progress changes uncommitted. Existing UI, documentation, and
08a–08d changes were preserved; no later slice was touched.

Old owner -> new owner (symbols and paths):

* The existing public `CreateJoinArgs` graph contract in
  `src/orchestrator/graph/macros.py` remains the domain/validation owner and is
  now exported from `orchestrator.graph`.
* New immutable `CREATE_JOIN_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` owns the shared tool name,
  description, complete join argument schema, nested source schema, and
  validation boundary. The catalog inlines local Pydantic definitions into the
  wire schema so nested `sources` has no dangling `$ref`.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec. `graph/macros.py` remains the sole owner of join macro
  expansion, source-port defaults, source ordering, and semantic policy.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`create_join` schema and the old FastMCP function/signature and conditional
argument construction were deleted. Both adapters now route the complete
catalog inputs, including `role`, `source_ids`, and ordered `sources`, through
the existing graph router. Existing allowlist authorization, normalization,
omitted-versus-null behavior, and MCP result/error envelopes remain unchanged.
`submission.py`, `graph/macros.py` behavior, and 08f/later tools were not
changed.

Compatibility exports retained, with callers/reason: `CreateJoinArgs` is
publicly exported from `orchestrator.graph`; `CREATE_JOIN_TOOL` is publicly
exported from `orchestrator.runners` for both runner adapters. Existing tool
names and routing exports remain unchanged. No compatibility alias for the
removed duplicated schema or FastMCP function was needed.

Evidence: pre-edit Codex/MCP schemas and actual routing behavior were captured
before editing. New regressions assert the complete typed join contract,
nested source schema, Codex/MCP schema parity, ordered source preservation,
role and source bindings, omitted versus explicit null preservation, MCP
result/error envelopes, extra-field rejection, and allowlist non-exposure.
Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 198 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* Initial sandboxed `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,474 passed, 5 skipped, 12 environment-permission/network failures in unrelated supervisor, submission-gate, and diagnostic-CLI tests.
* Authorized `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` rerun with the required loopback, process-group, dependency-resolution, and isolated-Git permissions — 6,486 passed, 5 skipped.
* `git diff --check` — passed.
* `rg` inspection confirms one `CREATE_JOIN_TOOL` catalog owner, one Codex catalog registration, one FastMCP catalog registration, and no old `create_join` adapter function or duplicated Codex schema body.

Unresolved failures or blocked decisions: none. The initial sandbox-only
failures were eliminated by the authorized environment rerun and did not
involve 08e code.

Next slice ID and any path changes it needs: `08f — Migrate request_gate`.
Reuse `GraphToolSpec`, `_CatalogFastMCP`, and the public graph-argument export
pattern; migrate only `request_gate` in the two adapters and preserve its gate
request payload. Do not alter 08g or later tools in that task.

## Slice 08f handoff

Slice ID and title: `08f — Migrate request_gate`

Status and source revision/worktree: complete; current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84` on `main`, with
slices `01`–`08f` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–08e changes were preserved; no later slice was touched.

Old owner -> new owner (symbols and paths):

* The existing public `RequestGateArgs` graph contract in
  `src/orchestrator/graph/macros.py` remains the macro validation owner and is
  now exported from `orchestrator.graph`. Its authority list keeps the existing
  non-empty-input constraint.
* New immutable `REQUEST_GATE_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` owns the shared tool name,
  description, complete gate-request argument schema, patch envelope, and
  validation boundary.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec. The graph macro implementation remains the sole owner of
  gate expansion, human-gate defaults, authority-request validation, and
  semantic policy.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`request_gate` schema was removed, and the old FastMCP function/signature and
conditional argument construction were deleted. Both adapters now route the
complete catalog inputs through the existing graph router, preserving
allowlist authorization, ordering, normalization, explicit-null macro fields,
omitted-versus-null rationale handling, and the MCP result/error envelopes.
`submission.py`, unrelated tools, and 08g+ tools were not changed.

Compatibility exports retained, with callers/reason: `RequestGateArgs` is
publicly exported from `orchestrator.graph`; `REQUEST_GATE_TOOL` is publicly
exported from `orchestrator.runners` for both runner adapters. Existing tool
names, allowlists, and routing exports remain unchanged. No compatibility alias
for the removed duplicated schema or FastMCP function was needed.

Evidence: current pre-edit Codex/MCP schemas and actual MCP invocation behavior
were captured before editing. The pre-edit Tools group passed 198 tests. New
regressions assert the complete typed gate payload, Codex/MCP catalog schema
parity, omitted versus explicit-null preservation, MCP result/error envelopes,
extra-field rejection, and allowlist non-exposure. Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 200 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `git diff --check` — passed.

Unresolved failures or blocked decisions: none. No full application suite was
required by the 08f card; the focused Tools group and all slice boundary/static
checks pass.

Next slice ID and any path changes it needs: `08g — Migrate retire_or_supersede`.
Reuse `GraphToolSpec`, `_CatalogFastMCP`, and the public graph-argument export
pattern; migrate only `retire_or_supersede` in the two adapters and preserve
retirement versus supersession fields. Do not alter 08h or later tools in that
task.

## Slice 08g handoff

Slice ID and title: `08g — Migrate retire_or_supersede`

Status and source revision/worktree: complete; current `main` worktree based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices `01`–`08g`
and the review/progress changes uncommitted. Existing UI, documentation, and
08a–08f changes were preserved; no later slice was touched.

Old owner -> new owner (symbols and paths):

* The existing public `RetireOrSupersedeArgs` graph contract remains the macro
  validation and expansion owner in `src/orchestrator/graph/macros.py` and is
  now exported from `orchestrator.graph`.
* New immutable `RETIRE_OR_SUPERSEDE_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` owns the shared tool name,
  description, complete patch-envelope argument schema, and validation
  boundary for retirement and supersession inputs.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`retire_or_supersede` schema was removed, and the old FastMCP function/signature
and conditional argument construction were deleted. Both adapters now route
the complete catalog inputs through the existing graph router, preserving the
retirement and supersession action fields, replacement operations, allowlist
authorization, macro normalization, omitted-versus-explicit-null behavior, and
the MCP result/error envelopes. `submission.py`, the macro expansion body, and
08h/later tools were not changed.

Compatibility exports retained, with callers/reason:
`RetireOrSupersedeArgs` is publicly exported from `orchestrator.graph` as the
existing macro contract; `RETIRE_OR_SUPERSEDE_TOOL` is publicly exported from
`orchestrator.runners` for both runner adapters. Existing tool names,
allowlists, and routing exports remain unchanged. No compatibility alias for
the removed duplicated schema or FastMCP function was needed.

Evidence: pre-edit Codex/MCP advertised schemas and actual retirement,
supersession, replacement-operation, explicit-null, and result-envelope
invocations were captured before editing. The pre-edit Tools group passed 200
tests. New regressions assert catalog schema parity, both retirement modes,
replacement operation preservation, omitted versus explicit-null behavior,
MCP result/error envelopes, extra-field rejection, and allowlist
non-exposure. Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 202 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* Initial sandboxed `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,478 passed, 5 skipped, 12 unrelated environment-permission/network failures.
* Authorized `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` rerun with required loopback, process-group, dependency-resolution, and isolated-Git permissions — 6,490 passed, 5 skipped.
* `git diff --check` — passed.
* `rg` inspection confirms one catalog owner, one Codex catalog registration,
  one FastMCP catalog registration, and no old `retire_or_supersede` adapter
  schema/function body. The 08h+ adapter implementations remain unchanged.

Unresolved failures or blocked decisions: none. The initial sandbox-only
failures were eliminated by the authorized environment rerun and did not
involve 08g code.

Next slice ID and any path changes it needs: `08h — Migrate
construct_reliable_plan_region`. Reuse the catalog and FastMCP adapter pattern;
migrate only 08h in the next task. Do not alter 08i or later tools in that task.

## Slice 08h handoff

Slice ID and title: `08h — Migrate construct_reliable_plan_region`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`08h` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–08g changes were preserved; no later slice was touched.

Old owner -> new owner (symbols and paths):

* The public `ConstructReliablePlanRegionArgs` graph contract in
  `src/orchestrator/graph/macros.py` remains the semantic validation owner and
  is now exported from `orchestrator.graph`. Its reliable-plan dependency
  description and canonical executable-check schema remain part of the public
  contract.
* Immutable `CONSTRUCT_RELIABLE_PLAN_REGION_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` now owns the shared tool
  name, description, complete patch-envelope schema, required semantic fields,
  and validation boundary. Its wire-schema handling retains the canonical
  reliable-plan check titles and dependency guidance.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec. The reliable-plan preflight and planner authorization/order
  logic remain in `planner_tools.py` and the existing router.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`construct_reliable_plan_region` schema was removed, and the old FastMCP
function/signature, annotations, and conditional argument construction were
deleted. Both adapters now register the catalog spec and route the complete
received argument mapping through the existing graph router, preserving
required fields, reliable-plan preflight, normalization, omitted-versus-null
envelope behavior, and MCP result/error envelopes. `submission.py`, unrelated
tools, and all 08i+ compatibility authoring surfaces were unchanged.

Compatibility exports retained, with callers/reason:
`ConstructReliablePlanRegionArgs` is publicly exported from `orchestrator.graph`
for the catalog's domain contract; `CONSTRUCT_RELIABLE_PLAN_REGION_TOOL` is
publicly exported from `orchestrator.runners` for both runner adapters. Existing
tool names, allowlists, ordering, prompt guidance, and reliable-plan required
tool names remain unchanged. No compatibility alias for the removed adapter
schema or FastMCP function was needed.

Evidence: pre-edit advertised schemas and current MCP routing behavior were
inspected before editing; the pre-edit Tools group plus constructor tests passed
217 tests. Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 202 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_reliable_plan_region_constructor.py` — 15 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_reliable_plan_region_constructor.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_reliable_plan_region_constructor.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `git diff --check` — passed.

Regression assertions cover reliable-plan constructor exposure and fail-closed
preflight, exact required schema fields, canonical executable-check and
dependency schemas, Codex/MCP schema parity, controller routing, and existing
constructor behavior. No unresolved failures or blocked decisions.

Next slice ID and any path changes it needs: `08i — Migrate
create_discovery_region`. Reuse the catalog and FastMCP adapter pattern; migrate
only 08i in the next task. Do not alter 08j or later tools in that task.

## Slice 08i handoff

Slice ID and title: `08i — Migrate create_discovery_region`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`08i` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–08h changes were preserved; no later slice was touched.

Old owner -> new owner (symbols and paths):

* The public `CreateDiscoveryRegionArgs` graph contract in
  `src/orchestrator/graph/macros.py` remains the compatibility authoring and
  semantic validation owner and is now exported from `orchestrator.graph`.
* Immutable `CREATE_DISCOVERY_REGION_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` now owns the shared tool
  name, description, complete discovery-region argument schema, and validation
  boundary.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec. The discovery macro implementation remains the sole owner
  of worker defaults, repository-analysis semantics, requirement inputs, and
  read-only invariants.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`create_discovery_region` schema was removed, and the old FastMCP function,
signature, annotations, and conditional argument construction were deleted.
Both adapters now register the catalog spec and route the complete received
argument mapping through the existing graph router, preserving allowlist
authorization, deterministic ordering, normalization, omitted-versus-null
envelope behavior, compatibility fields, and MCP result/error envelopes.
`submission.py`, `graph/macros.py` behavior, and 08j+ tools were not changed.

Compatibility exports retained, with callers/reason:
`CreateDiscoveryRegionArgs` is publicly exported from `orchestrator.graph` as
the existing macro contract; `CREATE_DISCOVERY_REGION_TOOL` is publicly
exported from `orchestrator.runners` for both runner adapters. Existing tool
names, allowlists, routing exports, and the compatibility authoring surface
remain unchanged. No compatibility alias for the removed adapter schema or
FastMCP function was needed.

Evidence: current pre-edit Codex/MCP advertised schemas and actual MCP
invocation behavior were captured before editing. New regressions assert the
public discovery contract, Codex/MCP schema parity, required and optional
fields, omitted versus explicit optional values, normalized routing order, MCP
result/error envelopes, extra-field rejection, and allowlist non-exposure.
Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 204 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `git diff --check` — passed.
* `rg` inspection confirms one `CREATE_DISCOVERY_REGION_TOOL` catalog owner,
  one Codex catalog registration, one FastMCP catalog registration, no old
  `create_discovery_region` adapter function or duplicated schema body, and
  the 08j+ adapter implementations remain unchanged.

Unresolved failures or blocked decisions: none. No full application suite was
required by the 08i card; the focused Tools group and all slice boundary/static
checks pass.

Next slice ID and any path changes it needs: `08j — Migrate
create_plan_verification`. Reuse `GraphToolSpec`, `_CatalogFastMCP`, and the
public graph-argument export pattern; migrate only 08j in the next task. Do
not alter 08k or later tools in that task.

## Slice 08j handoff

Slice ID and title: `08j — Migrate create_plan_verification`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`08j` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–08i changes were preserved; no later slice was touched.

Old owner -> new owner (symbols and paths):

* The public `CreatePlanVerificationArgs` graph contract in
  `src/orchestrator/graph/macros.py` remains the compatibility authoring and
  semantic validation owner and is now exported from `orchestrator.graph`.
* Immutable `CREATE_PLAN_VERIFICATION_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` now owns the shared tool
  name, description, complete plan-verification argument schema, and
  validation boundary.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec. Existing routing, normalization, and graph authorization
  remain in `graph_tool_routing.py` and the current graph dispatcher.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`create_plan_verification` schema was removed, and the old FastMCP function,
signature, annotations, and conditional argument construction were deleted.
Both adapters now register the catalog spec and route the complete received
argument mapping through the existing graph router, preserving required fields,
compatibility authoring, ordering, normalization, omitted-versus-null envelope
behavior, allowlist authorization, and MCP result/error envelopes.
`submission.py`, `graph/macros.py` behavior, and 08k+ tools were unchanged.

Compatibility exports retained, with callers/reason:
`CreatePlanVerificationArgs` is publicly exported from `orchestrator.graph` as
the existing macro contract; `CREATE_PLAN_VERIFICATION_TOOL` is publicly
exported from `orchestrator.runners` for both runner adapters. Existing tool
names, allowlists, ordering, and routing exports remain unchanged. No
compatibility alias for the removed duplicated schema or FastMCP function was
needed.

Evidence: pre-edit Codex/MCP advertised schemas and actual Codex/MCP
invocations were captured before editing, including omitted optionals, explicit
optional values, explicit nulls, normalized macro payloads, and result
envelopes. New regressions assert catalog schema parity, required and optional
fields, compatibility authoring, omitted-versus-null behavior, extra-field
rejection, MCP result/error envelopes, and allowlist non-exposure. Completion
checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 206 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `git diff --check` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` in the sandbox — 6,481 passed, 5 skipped, 13 unrelated environment-permission/network failures.
* Authorized `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` rerun — 6,493 passed, 5 skipped, 1 failure in the existing 08h `construct_reliable_plan_region` null-command validation path (`tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller`); no 08j code is involved.
* `rg` inspection confirms one `CREATE_PLAN_VERIFICATION_TOOL` catalog owner,
  one Codex catalog registration, one FastMCP catalog registration, no old
  `create_plan_verification` adapter function or duplicated schema body, and
  the 08k+ adapter implementations remain unchanged.

Unresolved failures or blocked decisions: no 08j-specific issues. The one
authorized full-suite failure is pre-existing in the 08h reliable-plan
validation path and was not changed by this slice; it should be addressed
before treating the repository-wide suite as fully green.

Next slice ID and any path changes it needs: `08k — Migrate
create_successor_planner`. Reuse the catalog and FastMCP adapter pattern;
migrate only 08k in the next task. Do not alter 08l or later tools in that task.

## Slice 08k handoff

Slice ID and title: `08k — Migrate create_successor_planner`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`08k` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–08j changes were preserved; no later slice was touched.

Old owner -> new owner (symbols and paths):

* The public `CreateSuccessorPlannerArgs` graph contract in
  `src/orchestrator/graph/macros.py` remains the compatibility authoring and
  semantic validation owner and is now exported from `orchestrator.graph`.
* Immutable `CREATE_SUCCESSOR_PLANNER_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` now owns the shared tool
  name, description, complete successor-planner argument schema, and
  validation boundary, including the plan-source and requirement-source
  compatibility fields.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog spec. The successor-planner macro implementation remains the
  sole owner of graph expansion and semantic policy.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`create_successor_planner` schema was removed, and the old FastMCP function,
signature, conditional argument construction, and `_add_tool` registration
were deleted. Both adapters now register the catalog spec and route the
complete received argument mapping through the existing graph router,
preserving planner-tool authorization and order, normalization,
omitted-versus-explicit-null behavior, compatibility authoring fields, and
the existing MCP result/error envelope. `submission.py`, unrelated tools,
and 08l/08m implementations were not changed.

Compatibility exports retained, with callers/reason:
`CreateSuccessorPlannerArgs` is publicly exported from `orchestrator.graph` as
the existing macro contract; `CREATE_SUCCESSOR_PLANNER_TOOL` is publicly
exported from `orchestrator.runners` for both runner adapters. Existing tool
names, allowlists, routing exports, and compatibility fields remain unchanged.
No compatibility alias for the removed adapter schema or FastMCP function was
needed.

Evidence: pre-edit advertised schemas and invocation behavior were captured
before editing. Codex advertised the flat patch envelope with the old optional
fields; FastMCP inferred a looser schema with defaults and dropped explicit
null optionals. New regressions assert the catalog contract and parity,
required and optional fields, compatibility authoring fields, omitted versus
explicit-null preservation, normalized routing order, MCP result/error
envelopes, extra-field rejection, and allowlist non-exposure. Completion
checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 208 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `git diff --check` — passed.
* Initial sandboxed `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,483 passed, 5 skipped, 13 environment-permission/network failures unrelated to 08k.
* Authorized `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` rerun with the required loopback, process-group, dependency-resolution, and isolated-Git permissions — 6,495 passed, 5 skipped, 1 failure in the existing 08h `construct_reliable_plan_region` null-command validation path (`tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller`); no 08k code is involved.
* `rg` inspection confirms one `CREATE_SUCCESSOR_PLANNER_TOOL` catalog owner,
  one Codex catalog registration, one FastMCP catalog registration, no old
  `create_successor_planner` adapter schema/function body, and that 08l/08m
  implementations remain unchanged.

Unresolved failures or blocked decisions: no 08k-specific issues. The one
authorized full-suite failure is the pre-existing 08h reliable-plan null
command validation failure recorded by 08j; it was not changed by this slice
and should be addressed before treating the repository-wide suite as fully
green.

Next slice ID and any path changes it needs: `08l — Migrate
create_effectful_batch`. Reuse the catalog and FastMCP adapter pattern;
migrate only 08l in the next task. Do not alter 08m or later tools in that task.

## Slice 08l handoff

Slice ID and title: `08l — Migrate create_effectful_batch`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`08l` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–08k changes were preserved; no later slice was touched.

Old owner -> new owner (symbols and paths):

* The public `CreateEffectfulBatchArgs` graph contract in
  `src/orchestrator/graph/macros.py` remains the compatibility authoring and
  semantic validation owner and is now exported from `orchestrator.graph`.
* Immutable `CREATE_EFFECTFUL_BATCH_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` now owns the shared tool
  name, description, complete patch-envelope schema, required semantic fields,
  optional batch fields, and validation boundary.
* Codex dynamic metadata in `src/orchestrator/runners/agents/codex/common.py`
  and graph FastMCP registration in
  `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume that catalog
  spec. The effectful-batch macro implementation remains the sole owner of
  graph expansion and semantic policy.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`create_effectful_batch` schema was removed, and the old FastMCP function,
signature, annotations, and manual argument construction were deleted. Both
adapters now register the catalog spec and route through the existing graph
router. The MCP adapter retains the old behavior of dropping explicit-null
optional values before routing, while non-null compatibility authoring fields,
authorization/order, normalization, and result/error envelopes remain intact.
`submission.py`, unrelated tools, and 08m were not changed by this slice.

Compatibility exports retained, with callers/reason:
`CreateEffectfulBatchArgs` is publicly exported from `orchestrator.graph` as
the existing macro contract; `CREATE_EFFECTFUL_BATCH_TOOL` is publicly
exported from `orchestrator.runners` for both runner adapters. Existing tool
names, allowlists, routing exports, and compatibility authoring fields remain
unchanged. No compatibility alias for the removed adapter schema or FastMCP
function was needed.

Evidence: pre-edit advertised schemas and actual MCP invocation behavior were
captured before editing. Codex advertised the flat patch envelope with the
required batch fields and non-null optional properties; FastMCP inferred a
looser function schema with defaults and nullable optional parameters, and the
old invocation path dropped explicit-null optionals before routing. The new
regression asserts catalog-owned Codex/MCP schema parity, required and
optional compatibility fields, omitted-versus-explicit-null normalization,
normalized routing order, MCP result/error envelopes, extra-field rejection,
and allowlist non-exposure.

Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 209 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `git diff --check` — passed.
* The inherited authorized full-suite result remains 6,495 passed, 5 skipped,
  and 1 failure in
  `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller`.
  A focused rerun after 08l reproduces the same pre-existing 08h
  `construct_reliable_plan_region` null-command validation failure; no 08l code
  is involved.
* `rg` inspection confirms one `CREATE_EFFECTFUL_BATCH_TOOL` catalog owner,
  one Codex catalog registration, one FastMCP catalog registration, no old
  `create_effectful_batch` adapter schema/function body, and that 08m and
  `submission.py` remain unchanged by this slice.

Unresolved failures or blocked decisions: no 08l-specific issues. The one
authorized full-suite failure is the pre-existing 08h reliable-plan null
command validation failure recorded by 08j and 08k; it was reproduced after
08l and should be addressed before treating the repository-wide suite as fully
green.

Next slice ID and any path changes it needs: `08m — Migrate submit_graph_patch`.
Reuse the catalog and FastMCP adapter pattern; migrate only 08m in the next
task. Do not alter later slices in that task.

## Slice 08m handoff

Slice ID and title: `08m — Migrate submit_graph_patch`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`08m` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–08l changes were preserved; slice 09 and all later
slices were not touched.

Old owner -> new owner (symbols and paths):

* The flat `SubmitGraphPatchArgs` compatibility contract now lives in
  `src/orchestrator/graph/macros.py` and is exported through
  `orchestrator.graph`.
* Immutable `SUBMIT_GRAPH_PATCH_TOOL` and `SubmitGraphPatchToolSpec` in
  `src/orchestrator/runners/graph_tool_catalog.py` now own the tool identity,
  Codex nested-or-flat schema, FastMCP flat schema, raw PatchOp schema, and
  argument validation boundary.
* Codex dynamic metadata in
  `src/orchestrator/runners/agents/codex/common.py` and graph FastMCP
  registration in `src/orchestrator/graph_runtime/graph_mcp_tools.py` consume
  that catalog entry. Existing normalization and dispatch remain owned by
  `graph_tool_routing.py`.

Production callers migrated; old bodies/aliases removed: the duplicated Codex
`submit_graph_patch_spec`, `_raw_patch_op_schema` helper, and FastMCP
`submit_graph_patch` function/signature/argument construction were removed.
Both adapters now register or advertise the catalog entry while routing the
original payload through `route_tool_call`. Nested Codex patch wrapping,
flat-MCP invocation, raw ops/macros, atomic ordering, authorization, omitted
versus explicit-null values, and each adapter's result/error envelope remain
unchanged. `submission.py`, unrelated tools, slice 09, and all later slices
were not changed.

Compatibility exports retained, with callers/reason:
`SubmitGraphPatchArgs` remains available from `orchestrator.graph` as the
typed compatibility contract; `SUBMIT_GRAPH_PATCH_TOOL` and
`SubmitGraphPatchToolSpec` are available from `orchestrator.runners` for the
two runner adapters. Existing `route_tool_call` and graph allowlist exports
remain unchanged; no compatibility alias for the removed adapter schema or
FastMCP function was needed.

Evidence: pre-edit advertised schemas and invocation behavior were captured
before editing. Codex advertised the nested legacy `patch` envelope plus flat
raw-op/macro forms with an `anyOf`; FastMCP advertised the flat envelope with
inferred field titles and no defaults, and its old handler preserved omitted
optionals while forwarding explicit nulls. The new assertions verify catalog
ownership of both schemas, strict Codex raw-op metadata, patch wrapping,
authorization/order and normalization through the existing router, omitted
versus explicit-null preservation, and MCP result/error envelopes.

Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py` — 209 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — 8 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph/macros.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/agents/codex/common.py` — passed.
* `git diff --check` — passed.
* Authorized `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,496 passed, 5 skipped, 1 failure in the inherited 08h `construct_reliable_plan_region` null-command validation path:
  `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller`.
  The failure occurs before the 08m submit call because the reliable-plan
  constructor rejects a null command binding; no 08m code is involved.
  The initial sandboxed run also had 13 environment-only failures involving
  loopback/process permissions and dependency DNS; the authorized rerun
  removed those failures.
* `rg` inspection confirms one `SUBMIT_GRAPH_PATCH_TOOL` catalog owner, one
  Codex catalog registration, one FastMCP catalog registration, no old
  `submit_graph_patch_spec`, raw-schema helper, or FastMCP function body, and
  that `submission.py`, slice 09, and all later slices remain unchanged.

Unresolved failures or blocked decisions: no 08m-specific issues. The one
authorized full-suite failure is the pre-existing 08h reliable-plan null
command validation failure recorded by 08j–08l; it should be addressed before
treating the repository-wide suite as fully green.

Next slice ID and any path changes it needs: `09 — Finish transport catalog
integration`. Do not start it as part of this slice.

## Slice 09 handoff

Slice ID and title: `09 — Finish transport catalog integration`

Status and source revision/worktree: complete; current `main` worktree is
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`09` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–08m changes were preserved. Slice 10 and all later
slices were not touched.

Old owner -> new owner (symbols and paths):

* `submission_tool_input_schema` and `validate_submission_arguments` remain
  owned by `src/orchestrator/runners/submission.py`.
* `SubmissionToolSpec` and immutable `SUBMIT_TOOL` in
  `src/orchestrator/runners/graph_tool_catalog.py` now own the catalog-facing
  submit identity and delegate schema/validation to that canonical owner for
  every contract variant.
* `GraphCallbackToolSpec`, `GRADE_TOOL`, and
  `REQUEST_CLARIFICATION_TOOL` in the same catalog own shared callback
  identity, descriptions, and the preserved `grade`/`graph_grade` alias.
* Shared callback name checks in
  `src/orchestrator/runners/graph_tool_routing.py` now consume those catalog
  entries; routing behavior and callback payload normalization are unchanged.

Production callers migrated; old bodies/aliases removed: Codex dynamic tool
advertising now consumes `SUBMIT_TOOL.codex_spec()` and the shared callback
metadata while retaining its existing provider schema dictionaries for grade
and clarification. FastMCP's typed submit schema and decision ingress now use
`SUBMIT_TOOL.input_schema()`; its MCP-specific title/extra-field dialect,
`graph_grade` alias, result/error envelopes, and function-signature handling
remain adapter-owned. No duplicate canonical submit schema was introduced.
CLI graph execution continues to use the shared graph MCP/routing path; no
additional caller migration was required. OpenHands' native `orc_*` and
`docker_orc_*` tools remain deliberately provider-specific because they do not
share the Codex/FastMCP transport contract.

Compatibility exports retained, with callers/reason: `SUBMIT_TOOL`,
`SubmissionToolSpec`, `GRADE_TOOL`, `REQUEST_CLARIFICATION_TOOL`, and
`GraphCallbackToolSpec` are exported from `orchestrator.runners` for both
transport adapters. Existing `submission.py` helpers, `grade` routing name,
MCP `graph_grade` alias, `request_clarification`, `route_graph_tool_call`,
OpenHands tool names, and all public runner exports remain available.

Evidence: before editing, `rg` captured the separate Codex submit/grade/
clarification metadata, FastMCP typed-submit function/schema path, shared
routing branches, planner tool order, OpenHands provider tools, and the
existing public exports. The focused acceptance group passes:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py tests/unit/test_graph_tool_routing.py tests/unit/test_reliable_plan_tool_exposure.py tests/unit/test_advisory_submission.py tests/integration/test_graph_mcp_dispatcher.py tests/integration/test_graph_mcp_second_runner_smoke.py tests/unit/test_codex_server_parity.py` — 230 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_decision_schema_consumers.py tests/unit/test_codex_server_transport.py -k 'submit or decision or rejection or ack or catalog'` — 41 passed, 27 deselected.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/graph_tool_routing.py src/orchestrator/runners/agents/codex/common.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/graph_tool_routing.py src/orchestrator/runners/agents/codex/common.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py tests/unit/test_codex_server_common.py tests/unit/test_graph_mcp_tools.py` — passed after formatting the two edited files.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/graph_tool_routing.py src/orchestrator/runners/agents/codex/common.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/runners/graph_tool_catalog.py src/orchestrator/runners/graph_tool_routing.py src/orchestrator/runners/agents/codex/common.py src/orchestrator/graph_runtime/graph_mcp_tools.py src/orchestrator/runners/__init__.py` — passed.
* `git diff --check` — passed.
* Sandboxed `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,486 passed, 5 skipped, 13 failed total: 12 environment-only failures caused by Darwin process-group/loopback permissions or dependency DNS, plus the inherited graph failure below.
* Authorized `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,498 passed, 5 skipped, 1 failure: the inherited 08h
  `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller`.
  It still fails before the 08m/09 submit path because
  `construct_reliable_plan_region` rejects a check with
  `command_binding: null`; no slice 09 code is involved.
* `rg` confirms one catalog owner for submit/callback metadata, Codex and
  FastMCP catalog consumption, preserved provider aliases, unchanged
  OpenHands-native registrations, and no slice 10+ paths changed.

Unresolved failures or blocked decisions: no slice 09-specific issues. The
single authorized full-suite failure is the inherited 08h reliable-plan
null-command validation failure recorded by 08j–08m; it remains deliberately
preserved and should be addressed before treating the repository-wide suite as
fully green.

Next slice ID and any path changes it needs: `10 — Separate authored decision
contracts and schema identity`. Do not start it as part of this slice.

## Slice 10 handoff

Slice ID and title: `10 — Separate authored decision contracts and schema identity`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`10` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–09 changes were preserved. Slices 11a+ were not touched.

Old owner -> new owner (symbols and paths):

* Authored answer models, aliases, validators, six schema/hash functions, and
  `decision_answer_schema` moved from `src/orchestrator/graph/decisions.py` to
  `src/orchestrator/graph/decision_contracts.py`.
* The immutable `DecisionFamilyContract` tuple
  `DECISION_FAMILY_CATALOG` now owns only the six families' schema IDs,
  versions, canonical schema/hash factories, and authored-schema capabilities.
* `src/orchestrator/graph/decisions.py` retains runtime-owned context models,
  applicability resolution, compilation, submission receipts, and declarations;
  it consumes the contract module and remains the compatibility facade.

Production callers migrated; old bodies/aliases removed: `decisions.py` no
longer defines the authored family models or schema/hash bodies. Its runtime
resolution, compilation, and receipt code continues to call the same public
entry points, now backed by the catalog. The old model bodies were removed;
the only remaining `ImplementationPlanCompilation` match is the runtime
compilation model, not an authored answer contract.

Compatibility exports retained, with callers/reason: all prior
`orchestrator.graph` decision models, schema IDs/versions, schema/hash
functions, declarations, dispatch, context, compilation, and receipt exports
remain available. `DECISION_FAMILY_CATALOG`, `DecisionFamilyContract`, and
`DecisionFamilyName` are additionally exposed from the graph facade for the
new graph-owned identity contract.

Evidence: before editing, the six literal identities were captured from the
existing public decision functions. The new regression
`tests/unit/test_decision_contract_identity.py` stores the complete canonical
schema JSON for every family, including titles, `$defs`, defaults, and union
ordering, and asserts the literal IDs, version `1`, and hashes below:

* `discovery_brief` — `orchestrator.reliable-plan.discovery-brief` —
  `sha256:17548efb240a39a9c7bec1a0b05d5a8804503cccf832bc6daf0f09da59ca73d6`
* `implementation_plan` — `orchestrator.reliable-plan.decision-plan` —
  `sha256:cc5820d9dc5a673a8b7a6d945c71b045c2b23712891e0113571efd6742dc3590`
* `batch_decision` — `orchestrator.reliable-plan.batch-decision` —
  `sha256:9454532b331384a7dc4315c177b1f217064a6ac25775dd2fd8d51a29b1ed8ea4`
* `correction_decision` — `orchestrator.reliable-plan.correction-decision` —
  `sha256:a4488aa4476102b58fc195705b27543cc9e78ba6d76d453036e13cf59cee66bd`
* `verification_decision` — `orchestrator.reliable-plan.verification-decision` —
  `sha256:da6ea15bd8def72e32e1026e2cd946aec94f0089563516a98f9b3f32ee0a0bf8`
* `work_result` — `orchestrator.reliable-plan.work-result` —
  `sha256:03a51b53362de67b8b39d51f83cfaf6ae66c263df997f80fa8bebdc7ff4265ad`

Completion checks pass:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_decision_contract_identity.py tests/unit/test_graph_decisions.py tests/unit/test_decision_schema_consumers.py tests/integration/test_graph_decision_runtime.py tests/integration/test_decision_answer_replay.py` — 167 passed in 87.62s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/decision_contracts.py src/orchestrator/graph/decisions.py src/orchestrator/graph/__init__.py tests/unit/test_decision_contract_identity.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/decision_contracts.py src/orchestrator/graph/decisions.py src/orchestrator/graph/__init__.py tests/unit/test_decision_contract_identity.py` — 4 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/decision_contracts.py src/orchestrator/graph/decisions.py src/orchestrator/graph/__init__.py tests/unit/test_decision_contract_identity.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph/decision_contracts.py src/orchestrator/graph/decisions.py src/orchestrator/graph/__init__.py tests/unit/test_decision_contract_identity.py` — passed.
* `git diff --check` — passed.
* Sandboxed `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,487 passed, 5 skipped, 13 failed; 12 failures are environment-only Darwin process-group/loopback/dependency-DNS failures, and one is the inherited 08h graph failure below.
* Direct reproduction of `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — 1 failed for the unchanged 08h `construct_reliable_plan_region` validation of `command_binding: null`, before submit dispatch; no slice-10 code is involved.
* `rg` and status inspection confirm the authored bodies/schema functions are absent from `decisions.py`, the catalog has one owner for each identity, and no 11a+ implementation paths were changed.

Unresolved failures or blocked decisions: no slice-10-specific issues. The
inherited 08h null-command validation failure remains deliberately preserved.
The default gate's other 12 failures are environmental and unrelated to this
slice; the complete Decisions group is green.

Next slice ID and any path changes it needs: `11a — Separate decision family
logic: discovery brief`. Do not start 11a or any later slice in this task.

## Slice 11a handoff

Slice ID and title: `11a — Separate decision family logic: discovery brief`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`11a` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–10 changes were preserved. Slices 11b+ were not
touched.

Old owner -> new owner (symbols and paths):

* `ResolvedDiscoveryBriefContext`, `resolve_discovery_brief_context`, and
  `compile_discovery_brief` moved from
  `src/orchestrator/graph/decisions.py` to the cohesive graph-owned family
  module `src/orchestrator/graph/discovery_brief.py`.
* Shared exact decision authority/evidence mechanics required by discovery and
  existing decision callers moved to
  `src/orchestrator/graph/decision_support.py`: `DecisionApplicability`,
  `DecisionBoundInput`, `DecisionCompilation`,
  `DecisionContractResolutionError`, applicability resolution, exact input and
  requirement binding, canonical answer hashing, and legacy-recovery policy.
* `src/orchestrator/graph/decisions.py` remains the typed compatibility facade
  and explicit family dispatcher; `decision_contracts.py` remains the authored
  contract/schema owner.

Production callers migrated; old bodies/aliases removed: the discovery context
model and both discovery-family function bodies were removed from
`decisions.py`. Its discovery branches now dispatch to the family module, and
all existing graph/runtime/command/macro callers continue to use the public
facade. The family module and contract module do not import the dispatch
facade. No `Callable[..., Any]` or alternate discovery implementation was
introduced.

Compatibility exports retained, with callers/reason: all existing
`orchestrator.graph` exports for `ResolvedDiscoveryBriefContext`,
`resolve_discovery_brief_context`, and `compile_discovery_brief` remain
available through the facade. The new ownership regression asserts those
public symbols resolve to `orchestrator.graph.discovery_brief`; schema IDs,
versions, hashes, answer models, dispatch, applicability, evidence, compiled
record identities, and receipt models remain publicly compatible.

Evidence: the required pre-edit baseline passed 178 tests in the Decisions
group plus the discovery-brief tests. Completion evidence is:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/unit/test_graph_decisions.py tests/unit/test_decision_schema_consumers.py tests/integration/test_graph_decision_runtime.py tests/integration/test_decision_answer_replay.py tests/unit/test_initial_planning_decision.py` — 179 passed in 162.20s. This includes evidence resolution, applicability/staleness, rejection order, compiled record identity, receipt behavior, and the new public-owner assertion.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/decisions.py src/orchestrator/graph/decision_support.py src/orchestrator/graph/discovery_brief.py tests/unit/test_initial_planning_decision.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/decisions.py src/orchestrator/graph/decision_support.py src/orchestrator/graph/discovery_brief.py tests/unit/test_initial_planning_decision.py` — 4 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/decisions.py src/orchestrator/graph/decision_support.py src/orchestrator/graph/discovery_brief.py tests/unit/test_initial_planning_decision.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph/decisions.py src/orchestrator/graph/decision_support.py src/orchestrator/graph/discovery_brief.py tests/unit/test_initial_planning_decision.py` — passed.
* `git diff --check` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,488 passed, 5 skipped, 13 failed. Twelve failures are the inherited environment-only Darwin/sandbox or dependency-DNS cases: `test_reclaim_stale_child_terminates_verified_real_process_group`, `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`, `test_uv_installs_project_only_dependency_inside_disposable_environment`, `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases (`test_cli_legacy_run_needs_only_run_response`, `test_cli_present_empty_node_states_is_complete`, `test_cli_missing_malformed_or_wrong_run_graph_is_partial`, `test_cli_truncated_node_states_is_partial`, `test_cli_empty_or_malformed_failed_node_evidence_is_partial`, `test_cli_rejects_wrong_run_response_identity`, `test_cli_caps_node_reads_at_ten`, `test_cli_rejects_oversized_run_response`). The remaining failure is the inherited 08h `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller`; it still fails because `construct_reliable_plan_region` rejects `command_binding: null` before submit dispatch.
* `rg`/ownership inspection confirms no discovery-family bodies remain in `decisions.py`, the facade re-exports one family owner, the family/contract modules do not import the facade, and 11b+ paths remain untouched.

Unresolved failures or blocked decisions: no 11a-specific issues. Preserve the
known inherited 08h callback failure and the twelve environment-only failures
above; they were not changed by this slice.

Next slice ID and any path changes it needs: `11b — Separate decision family
logic: implementation plan`. Do not start 11b or any later slice in this task.

## Slice 11b handoff

Slice ID and title: `11b — Separate decision family logic: implementation plan`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`11b` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–11a changes were preserved. Slices 11c+ were not
touched.

Old owner -> new owner (symbols and paths):

* `ResolvedImplementationPlanContext`, `ImplementationPlanCompilation`,
  `resolve_implementation_plan_context`, and `compile_implementation_plan`
  moved from `src/orchestrator/graph/decisions.py` to the cohesive graph-owned
  family module `src/orchestrator/graph/implementation_plan.py`.
* The implementation-plan family module owns its context validation and
  controller-owned semantic-artifact compilation together. It reuses only the
  typed authority/evidence and answer-hash helpers from
  `src/orchestrator/graph/decision_support.py`; neither the family module nor
  the authored contract module imports the dispatch facade.

Production callers migrated; old bodies/aliases removed: the graph command
boundary, graph runtime dispatch, rejection-evidence replay, and public graph
facade continue to use the same typed compatibility entry points. The old
implementation-plan runtime context/compilation models and function bodies
are absent from `decisions.py`;
the facade retains explicit family dispatch for the shared `DecisionCompilation`
signature and re-exports the implementation-plan compiler's distinct typed
signature. No `Callable[..., Any]` or alternate implementation was introduced.

Compatibility exports retained, with callers/reason: `ImplementationPlanCompilation`,
`ResolvedImplementationPlanContext`, `compile_implementation_plan`, and
`resolve_implementation_plan_context` remain available through
`orchestrator.graph` and `orchestrator.graph.decisions`, preserving the
existing runtime call sites and record/receipt behavior. The new ownership
regression asserts that all four public symbols resolve to
`orchestrator.graph.implementation_plan`.

Evidence: the required pre-edit caller/ownership search identified the graph
boundary, runtime dispatch, rejection-evidence replay, and
`tests/unit/test_initial_planning_decision.py`; no later family callers were
changed. Completion evidence is:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync pytest --run-slow -n 0 --timeout=180 tests/unit/test_graph_decisions.py tests/unit/test_decision_schema_consumers.py tests/integration/test_graph_decision_runtime.py tests/integration/test_decision_answer_replay.py tests/unit/test_initial_planning_decision.py` — 180 passed in 160.77s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync ruff check src/orchestrator/graph/decisions.py src/orchestrator/graph/implementation_plan.py tests/unit/test_initial_planning_decision.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync ruff format --check src/orchestrator/graph/decisions.py src/orchestrator/graph/implementation_plan.py tests/unit/test_initial_planning_decision.py` — 3 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync python scripts/check_module_imports.py src/orchestrator/graph/decisions.py src/orchestrator/graph/implementation_plan.py tests/unit/test_initial_planning_decision.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync python scripts/check_signal_routing.py src/orchestrator/graph/decisions.py src/orchestrator/graph/implementation_plan.py tests/unit/test_initial_planning_decision.py` — passed.
* `git diff --check` — passed.
* The first focused run's one 30-second timeout was isolated and rerun with `--timeout=180`; `test_initial_discovery_failed_verifier_recovers_through_verified_second_repair` passed in 33.42s. The timeout was in pre-existing bounded Git source capture, not implementation-plan code.

Unresolved failures or blocked decisions: no 11b-specific issues. Preserve the
known inherited 08h callback failure and the twelve environment-only failures
recorded in the 11a handoff; they were not changed by this slice.

Next slice ID and any path changes it needs: `11c — Separate decision family
logic: batch decision`. Do not start 11c or any later slice in this task.

## Slice 11c handoff

Slice ID and title: `11c — Separate decision family logic: batch decision`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`11c` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–11b changes were preserved. Slices 11d+ were not
touched.

Old owner -> new owner (symbols and paths):

* `ResolvedBatchDecisionContext`, `resolve_batch_decision_context`, and
  `compile_batch_decision` moved from `src/orchestrator/graph/decisions.py` to
  the cohesive graph-owned family module
  `src/orchestrator/graph/batch_decision.py`.
* Shared exact plan-authority, direct-verifier-binding, and bounded amendment
  helpers required by both batch and correction callers moved to
  `src/orchestrator/graph/decision_support.py`.

Production callers migrated; old bodies removed: `decisions.py` remains the
typed compatibility facade and explicit family dispatcher. It re-exports the
batch family's public symbols and dispatches batch resolution and compilation,
but no longer implements the batch context model, resolver, compiler, or
amendment construction. The batch family, contract module, and shared support
module do not import the dispatch facade. No `Callable[..., Any]` or alternate
batch implementation was introduced.

Compatibility exports retained, with callers/reason:
`ResolvedBatchDecisionContext`, `compile_batch_decision`, and
`resolve_batch_decision_context` remain available through both
`orchestrator.graph` and `orchestrator.graph.decisions`, preserving all
existing graph/runtime/test callers. The new ownership regression in
`tests/unit/test_successor_amendment_decision.py` asserts that the public
symbols resolve to `orchestrator.graph.batch_decision`.

Evidence: the pre-edit caller search identified the public graph facade,
`tests/unit/test_graph_decisions.py`, and
`tests/unit/test_successor_amendment_decision.py`; no later family paths were
changed. Completion evidence is:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync pytest --run-slow -n 0 --timeout=180 tests/unit/test_graph_decisions.py tests/unit/test_decision_schema_consumers.py tests/integration/test_graph_decision_runtime.py tests/integration/test_decision_answer_replay.py tests/unit/test_successor_amendment_decision.py` — 197 passed in 184.82s. This covers batch evidence resolution, applicability/staleness, rejection order, compiled record identities, amendment/blocker/proceed receipts, and public-owner compatibility.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync ruff check src/orchestrator/graph/batch_decision.py src/orchestrator/graph/decision_support.py src/orchestrator/graph/decisions.py tests/unit/test_successor_amendment_decision.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync ruff format --check src/orchestrator/graph/batch_decision.py src/orchestrator/graph/decision_support.py src/orchestrator/graph/decisions.py tests/unit/test_successor_amendment_decision.py` — 4 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync python scripts/check_module_imports.py src/orchestrator/graph/batch_decision.py src/orchestrator/graph/decision_support.py src/orchestrator/graph/decisions.py tests/unit/test_successor_amendment_decision.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run --no-sync python scripts/check_signal_routing.py src/orchestrator/graph/batch_decision.py src/orchestrator/graph/decision_support.py src/orchestrator/graph/decisions.py tests/unit/test_successor_amendment_decision.py` — passed.
* `git diff --check` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,490 passed, 5 skipped, 13 failed in 137.86s. Twelve failures are the inherited environment-only Darwin/sandbox or dependency-DNS cases: `test_reclaim_stale_child_terminates_verified_real_process_group`, `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`, `test_uv_installs_project_only_dependency_inside_disposable_environment`, `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases (`test_cli_legacy_run_needs_only_run_response`, `test_cli_present_empty_node_states_is_complete`, `test_cli_missing_malformed_or_wrong_run_graph_is_partial`, `test_cli_truncated_node_states_is_partial`, `test_cli_empty_or_malformed_failed_node_evidence_is_partial`, `test_cli_rejects_wrong_run_response_identity`, `test_cli_caps_node_reads_at_ten`, `test_cli_rejects_oversized_run_response`). The remaining failure is the inherited 08h `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller`; it still fails because `construct_reliable_plan_region` rejects `command_binding: null` before submit dispatch.
* `rg`/ownership inspection confirms the batch model, resolver, compiler, and amendment helper bodies are absent from `decisions.py`; the facade retains explicit dispatch/re-exports; the batch, contract, and support modules do not import the facade; schema identity and public exports remain unchanged; and 11d+ paths remain untouched.

Unresolved failures or blocked decisions: no 11c-specific issues. Preserve the
known inherited 08h callback failure and the twelve environment-only failures
above; they were reproduced by the full gate and were not changed by this
slice.

Next slice ID and any path changes it needs: `11d — Separate decision family
logic: correction decision`. Do not start 11d or any later slice in this task.

## Slice 11d handoff

Slice ID and title: `11d — Separate decision family logic: correction decision`

Status and source revision/worktree: complete; current `main` worktree is based
on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`11d` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–11c changes were preserved. Slices 11e+ were not
touched.

Old owner -> new owner (symbols and paths):

* `ResolvedCorrectionDecisionContext`, `resolve_correction_decision_context`,
  `_resolve_plan_repair_context`, `_correction_gap_record`, and
  `compile_correction_decision` moved from
  `src/orchestrator/graph/decisions.py` to the cohesive graph-owned family
  module `src/orchestrator/graph/correction_decision.py`.
* The correction family module owns its failed-evidence/accepted-plan context
  resolution, rejected-plan repair lineage, gap classification record, and
  bounded correction compilation together. It reuses only typed authority,
  applicability, evidence-binding, amendment, and answer-hash helpers from
  `src/orchestrator/graph/decision_support.py`.

Production callers migrated; old bodies/aliases removed: `decisions.py`
remains the typed compatibility facade and explicit family dispatcher. It
re-exports the correction family's public symbols and dispatches correction
resolution and compilation, but no longer implements the correction context
model, resolver, repair-lineage helper, gap-record builder, or compiler.
`src/orchestrator/graph/macros.py` now imports the shared direct-verifier
evidence helper from `decision_support`, its actual owner. The family,
contract, and support modules do not import the dispatch facade. No
`Callable[..., Any]` or alternate correction implementation was introduced.

Compatibility exports retained, with callers/reason:
`ResolvedCorrectionDecisionContext`, `compile_correction_decision`, and
`resolve_correction_decision_context` remain available through both
`orchestrator.graph` and `orchestrator.graph.decisions`, preserving existing
graph/runtime/command/macro/test callers. The ownership regression in
`tests/unit/test_gap_correction_decision.py` asserts that the public symbols
resolve to `orchestrator.graph.correction_decision`. Correction schema IDs,
versions, hashes, answer models, dispatch, applicability, evidence, compiled
record identities, and receipt behavior remain publicly compatible.

Evidence: the pre-edit caller search identified the graph facade, decision
dispatch, graph macros, the Decisions group, and the two dedicated correction
test modules. Completion evidence is:

* `uv run pytest -q tests/unit/test_graph_decisions.py tests/unit/test_decision_schema_consumers.py tests/integration/test_graph_decision_runtime.py tests/integration/test_decision_answer_replay.py tests/unit/test_gap_correction_decision.py tests/unit/test_rejected_plan_correction_decision.py` — 185 passed.
* `uv run ruff check src/orchestrator/graph/decisions.py src/orchestrator/graph/correction_decision.py src/orchestrator/graph/macros.py tests/unit/test_gap_correction_decision.py` — passed.
* `uv run ruff format --check src/orchestrator/graph/decisions.py src/orchestrator/graph/correction_decision.py src/orchestrator/graph/macros.py tests/unit/test_gap_correction_decision.py` — 4 files already formatted.
* `uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph/decisions.py src/orchestrator/graph/correction_decision.py src/orchestrator/graph/macros.py` — passed.
* `uv run python scripts/check_signal_routing.py src/orchestrator/graph/__init__.py src/orchestrator/graph/decisions.py src/orchestrator/graph/correction_decision.py src/orchestrator/graph/macros.py` — passed.
* `git diff --check` — passed.
* `rg`/ownership inspection confirms the correction-family bodies are absent
  from `decisions.py`, the facade retains explicit typed dispatch/re-exports,
  the family/contract modules do not import the facade, and 11e+ paths remain
  untouched.

Unresolved failures or blocked decisions: no 11d-specific issues. The known
inherited 08h callback failure and twelve environment-only failures from the
11c handoff were not rerun in this slice and remain preserved unchanged:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the 08h
  `construct_reliable_plan_region` validation rejects `command_binding: null`
  before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures recorded
  in the 11a/11c handoffs remain unrelated to this slice.

Next slice ID and any path changes it needs: `11e — Separate decision family
logic: verification decision`. Do not start 11e or any later slice in this
task.

## Slice 11e handoff

Status and source revision/worktree: complete; current `main` worktree is
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`11e` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–11d changes were preserved. The 11f+ family
implementations were not moved or redesigned; `decisions.py`'s work-result
caller changed only to use the shared read-set helper.

Old owner -> new owner (symbols and paths):

* `VerificationObligation`, `MandatoryCheckReceipt`,
  `ResolvedVerificationDecisionContext`, `VerificationJudgmentArtifact`,
  `verification_judgment_declaration`, the verification evidence validators,
  `resolve_verification_decision_context`, and `compile_verification_decision`
  moved from `src/orchestrator/graph/decisions.py` to the cohesive graph-owned
  family module `src/orchestrator/graph/verification_decision.py`.
* The shared `bound_decision_read_set` helper moved to
  `src/orchestrator/graph/decision_support.py`, where it is used by both the
  verification and work-result families.

Production callers migrated; old bodies removed: `decisions.py` remains the
typed compatibility facade and explicit family dispatcher. It re-exports the
verification family's public symbols and dispatches verification resolution
and compilation, but no longer implements verification context resolution,
mandatory receipt validation, judgment construction, or report compilation.
The verification family, contract module, and shared support module do not
import the dispatch facade. No `Callable[..., Any]` or alternate verification
implementation was introduced.

Compatibility exports retained, with callers/reason:
`ResolvedVerificationDecisionContext`, `VerificationObligation`,
`MandatoryCheckReceipt`, `VerificationJudgmentArtifact`,
`compile_verification_decision`, `resolve_verification_decision_context`,
`verification_judgment_declaration`, and the verification judgment schema
constants remain available through both `orchestrator.graph` and
`orchestrator.graph.decisions`, preserving `_commands.py`, compiler
registration, graph/runtime, and test callers. The ownership regression
asserts that the moved runtime symbols resolve to
`orchestrator.graph.verification_decision`.

Evidence: the pre-edit caller search identified the graph facade,
`src/orchestrator/graph/_commands.py`, compiler registration, the Decisions
group, and the verification tests in `tests/unit/test_graph_decisions.py`.
Completion evidence is:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q --run-slow -n 0 --timeout=180 tests/unit/test_graph_decisions.py tests/unit/test_decision_schema_consumers.py tests/integration/test_graph_decision_runtime.py tests/integration/test_decision_answer_replay.py` — 167 passed in 85.49s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q tests/unit/test_decision_contract_identity.py` — 1 passed in 2.99s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/decisions.py src/orchestrator/graph/verification_decision.py src/orchestrator/graph/decision_support.py tests/unit/test_graph_decisions.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/decisions.py src/orchestrator/graph/verification_decision.py src/orchestrator/graph/decision_support.py tests/unit/test_graph_decisions.py` — 4 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph/decisions.py src/orchestrator/graph/verification_decision.py src/orchestrator/graph/decision_support.py tests/unit/test_graph_decisions.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph/__init__.py src/orchestrator/graph/decisions.py src/orchestrator/graph/verification_decision.py src/orchestrator/graph/decision_support.py tests/unit/test_graph_decisions.py` — passed.
* `git diff --check` — passed.
* Ownership inspection confirms the verification-family bodies are absent from `decisions.py`, the facade retains explicit typed dispatch/re-exports, the family/contract modules do not import the facade, public module exports resolve to the new owner, and no 11f+ family logic was moved or redesigned.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,492 passed, 5 skipped, 13 failed in 84.70s. Twelve failures are inherited environment-only Darwin/sandbox or dependency-DNS cases: `test_reclaim_stale_child_terminates_verified_real_process_group`, `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`, `test_uv_installs_project_only_dependency_inside_disposable_environment`, `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases (`test_cli_legacy_run_needs_only_run_response`, `test_cli_present_empty_node_states_is_complete`, `test_cli_missing_malformed_or_wrong_run_graph_is_partial`, `test_cli_truncated_node_states_is_partial`, `test_cli_empty_or_malformed_failed_node_evidence_is_partial`, `test_cli_rejects_wrong_run_response_identity`, `test_cli_caps_node_reads_at_ten`, `test_cli_rejects_oversized_run_response`). The remaining failure is the inherited 08h `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller`; it still fails because `construct_reliable_plan_region` rejects `command_binding: null` before submit dispatch.

Unresolved failures or blocked decisions: no 11e-specific issues. Preserve the
known inherited 08h callback failure and twelve environment-only failures
above; they were reproduced by the full gate and were not changed by this
slice.

Next slice ID and any path changes it needs: `11f — Separate decision family
logic: work result`. Do not start 11f or any later slice in this task.

## Slice 11f handoff

Status and source revision/worktree: complete; current `main` worktree is
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`11f` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–11e changes were preserved. Slice 12 and all later
slices were untouched.

Old owner -> new owner (symbols and paths):

* `ResolvedWorkResultContext`, `resolve_work_result_context`, and
  `compile_work_result` moved from `src/orchestrator/graph/decisions.py` to
  the cohesive graph-owned family module
  `src/orchestrator/graph/work_result.py`.
* The work-result family now owns its context model, applicability and exact
  evidence resolution, authored-answer validation, consequence identity, and
  decision-record compilation. It reuses only the shared typed authority,
  answer hashing, input binding, applicability, and read-set helpers from
  `src/orchestrator/graph/decision_support.py`.

Production callers migrated; old bodies removed: `decisions.py` remains the
typed compatibility facade and explicit family dispatcher. It re-exports the
work-result symbols and dispatches work-result resolution and compilation, but
no longer implements the work-result family. The work-result family,
contract module, and shared support module do not import the dispatch facade.
No `Callable[..., Any]` or alternate work-result implementation was
introduced.

Compatibility exports retained, with callers/reason:
`ResolvedWorkResultContext`, `compile_work_result`, and
`resolve_work_result_context` remain available through both
`orchestrator.graph` and `orchestrator.graph.decisions`, preserving graph
runtime, prompt, dispatch, and test callers. The ownership regression asserts
that the moved runtime symbols resolve to
`orchestrator.graph.work_result`. The schema identity remains owned by
`decision_contracts.py`; no contract model, schema ID, version, canonical JSON,
or hash was changed.

Evidence: the pre-edit caller search identified the graph facade, graph
runtime prompt/dispatch consumers, the Decisions group, and the work-result
coverage in `tests/unit/test_graph_decisions.py` and
`tests/integration/test_graph_decision_runtime.py`. Completion evidence is:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q tests/unit/test_graph_decisions.py -k 'work_result or verification_family_runtime_symbols'` — 13 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q --run-slow -n 0 --timeout=180 tests/unit/test_graph_decisions.py tests/unit/test_decision_schema_consumers.py tests/integration/test_graph_decision_runtime.py tests/integration/test_decision_answer_replay.py` — 168 passed in 89.07s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python examples/recovery/deterministic_lifecycle.py` — passed; status `passed`, graph/workflow `completed`, all seven model phases finalized, exact candidate readback, zero active leases/processes, and zero pending outbox items.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 --timeout=180 tests/integration/test_reliable_plan_product_path_qualification.py` — 10 passed in 436.27s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/decisions.py src/orchestrator/graph/work_result.py tests/unit/test_graph_decisions.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/decisions.py src/orchestrator/graph/work_result.py tests/unit/test_graph_decisions.py` — 3 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/__init__.py src/orchestrator/graph/decisions.py src/orchestrator/graph/work_result.py tests/unit/test_graph_decisions.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph/__init__.py src/orchestrator/graph/decisions.py src/orchestrator/graph/work_result.py tests/unit/test_graph_decisions.py` — passed.
* `git diff --check` — passed.
* Ownership inspection confirms the work-result family bodies are absent from
  `decisions.py`, the facade retains explicit typed dispatch/re-exports, the
  family/contract modules do not import the facade, public module exports
  resolve to the new owner, and slice 12+ paths remain untouched.

Unresolved failures or blocked decisions: no 11f-specific issues. Preserve the
known inherited 08h callback failure and twelve environment-only failures
from the 11e full-gate baseline; they were not rerun in this slice and no
11f-focused or Joined check changed them:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the
  inherited 08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures:
  `test_reclaim_stale_child_terminates_verified_real_process_group`,
  `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`,
  `test_uv_installs_project_only_dependency_inside_disposable_environment`,
  `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and
  the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases:
  `test_cli_legacy_run_needs_only_run_response`,
  `test_cli_present_empty_node_states_is_complete`,
  `test_cli_missing_malformed_or_wrong_run_graph_is_partial`,
  `test_cli_truncated_node_states_is_partial`,
  `test_cli_empty_or_malformed_failed_node_evidence_is_partial`,
  `test_cli_rejects_wrong_run_response_identity`,
  `test_cli_caps_node_reads_at_ten`, and
  `test_cli_rejects_oversized_run_response`.

Next slice ID and any path changes it needs: `12 — Move command emission
primitives`. Do not start slice 12 or any later slice in this task.

## Slice 12 handoff

Status and source revision/worktree: complete; current `main` worktree is
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`12` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–11f changes were preserved. No 13a+ implementation was
started.

Old owner -> new owner (symbols and paths):

* `Clock` and `IdGenerator` moved out of `_commands.py` and
  `command_models.py` into `src/orchestrator/graph/command_types.py`, which
  also owns the shared `EventFactory` type alias.
* Event payload policy, typed lease-payload normalization,
  `serialize_event_payload`, `event_factory`, and the registry-independent
  `command_rejected` constructor moved from `_commands.py` into
  `src/orchestrator/graph/event_emission.py`.
* `graph/commands/` handlers now import `Clock`, `IdGenerator`,
  `EventEnvelope`, and `GraphProjection` from their lower-level owners rather
  than `_commands.py`. `command_models.py`, the graph compiler, and the
  scenario harness likewise use the new primitive owners.

Production callers migrated; old bodies removed or intentionally retained:

The command registry still owns `COMMAND_SPECS` and `apply_command`, and the
existing family adapters still delegate to the unchanged command bodies in
`_commands.py`; this preserves handler signatures and keeps the real family
moves for 13a–13g. The private `_command_rejected` helper remains intentionally
retained with those command bodies until the relevant command-family move; the
public `command_rejected` compatibility export now resolves from
`event_emission.py`. The public graph facade and `graph.commands` package still
export `Clock`, `IdGenerator`, `event_factory`, and `serialize_event_payload`,
but those names resolve to the new lower-level owners. Primitive modules do not
import the command registry or any command-family handler. No projection
storage file was changed; the five-file projection boundary remains intact.

Compatibility exports retained, with callers/reason:
`Clock`, `IdGenerator`, `event_factory`, and `serialize_event_payload` remain
available through `orchestrator.graph` and `orchestrator.graph.commands` for
runtime, compiler, scenario, and test callers. Their identity and ownership
are covered by `tests/unit/test_graph_public_exports.py`.

Evidence: the pre-edit caller search identified all seven `graph/commands/`
modules, `command_models.py`, `graph/__init__.py`, `compiler.py`, and
`scenario.py`; no command-family implementation was moved. Starting hashes for
slice-12 tracked files that were unchanged at the 11f handoff and final hashes
are:

* `_commands.py`: `7ab242ac8ebdd2afb4d4a95d2187067262cb81bf` ->
  `87da09fd11fe0f2eb0a9df03739eb85ddafbbf98`.
* `command_models.py`: `26e1b09f7f023ac2784516609ccce56ca583d023` ->
  `57f1472c7eedc118e5b63d32e9e49d139f8cdaea`.
* `commands/__init__.py`: `3cfa190f88d7b30a97efb29f9676c41638cee789` ->
  `ec02c777042e35e2c6aa34d85190c4741513f5f9`.
* New owners: `command_types.py` ->
  `eb26c90b2cfbf727d313f59fc755994655203de4` and `event_emission.py` ->
  `989592b776f4ca60923ca451250663db49f073e5`.

Completion evidence is:

* Pre-edit Commands baseline — `uv run pytest -q tests/unit/test_graph_commands.py tests/unit/test_graph_runner_boundary_commands.py tests/unit/test_graph_public_exports.py tests/integration/test_graph_controller_transactions.py` — 313 passed.
* Pre-edit ten-file projection/replay baseline — the full `--run-slow -n 0`
  closure from `AGENTS.md` — 809 passed.
* Post-edit Commands group — the same command — 313 passed.
* Post-edit ten-file projection/replay closure — the same `--run-slow -n 0`
  command — 809 passed.
* Primitive ownership/public compatibility tests — `uv run pytest --run-slow -n 0 -q tests/unit/test_graph_public_exports.py` — 7 passed.
* `uv run python examples/recovery/deterministic_lifecycle.py` — passed;
  status `passed`, graph/workflow `completed`, exact candidate readback, seven
  finalized executions, zero active leases/processes, and zero pending outbox
  items.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,493 passed, 5
  skipped, 13 failed in 76.22s. The failures are the inherited 08h callback
  failure plus the same twelve environment-only failures listed below.
* Ruff check and format check on all slice-12 changed Python paths — passed;
  15 files already formatted.
* `uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `uv run python scripts/check_module_imports.py` on all slice-12 changed
  Python paths — passed.
* `uv run python scripts/check_signal_routing.py` on all slice-12 changed
  Python paths — passed.
* `git diff --check` — passed.
* Ownership inspection confirms event serialization/factory bodies are absent
  from `_commands.py`, public primitive exports resolve to the new owners,
  primitive modules do not depend on dispatch or handlers, command bodies and
  handler signatures remain in their pre-13 locations, and no 13a+ work was
  started.

Unresolved failures or blocked decisions: no 12-specific issues. Preserve the
known inherited 08h callback failure and twelve environment-only failures;
the default gate reproduced them unchanged:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the
  inherited 08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures:
  `test_reclaim_stale_child_terminates_verified_real_process_group`,
  `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`,
  `test_uv_installs_project_only_dependency_inside_disposable_environment`,
  `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and
  the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases:
  `test_cli_legacy_run_needs_only_run_response`,
  `test_cli_present_empty_node_states_is_complete`,
  `test_cli_missing_malformed_or_wrong_run_graph_is_partial`,
  `test_cli_truncated_node_states_is_partial`,
  `test_cli_empty_or_malformed_failed_node_evidence_is_partial`,
  `test_cli_rejects_wrong_run_response_identity`,
  `test_cli_caps_node_reads_at_ten`, and
  `test_cli_rejects_oversized_run_response`.

Next slice ID and any path changes it needs: `13a — Move lifecycle and
heartbeat implementations`. Do not start 13a or any later slice in this task.

## Slice 13a handoff

Status and source revision/worktree: complete; current `main` worktree is
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`13a` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–12 changes were preserved. Slices 13b and later were
untouched.

Old owner -> new owner (symbols and paths):

* `RUN_LIFECYCLE_TRANSITIONS`, `REOPEN_ACTOR_ROLES`,
  `TERMINAL_RUN_STATES`, `DEFAULT_OVERSIGHT_MAX_ATTEMPTS`, and
  `NONTERMINAL_RUN_STATES` moved from
  `src/orchestrator/graph/_commands.py` to
  `src/orchestrator/graph/commands/lifecycle.py`.
* `_apply_lifecycle_command`, `_has_passed_completion_decision`,
  `_lifecycle_completion_decision_event`, `_cancel_active_lease_events`, and
  `_apply_record_heartbeat` moved from `_commands.py` to the lifecycle family
  module. The lifecycle handlers now invoke these local implementations.

Production callers migrated; old bodies/aliases removed: `COMMAND_SPECS`,
payload models, and `apply_command` validation remain in
`src/orchestrator/graph/commands/__init__.py`. All eight lifecycle/heartbeat
registry entries resolve to handlers in `orchestrator.graph.commands.lifecycle`.
The old lifecycle and heartbeat bodies, `_lifecycle_event` helper, and the
`apply_lifecycle_command` / `apply_record_heartbeat` aliases were removed from
`_commands.py`. The remaining command families stay in `_commands.py`; their
uses of the lifecycle-owned terminal-state and oversight constants are
read-only shared references. Lifecycle uses the slice-12 primitive owners for
`Clock`, `EventFactory`, `IdGenerator`, canonical rejection events, and typed
lease-event payloads.

Compatibility exports retained, with callers/reason:
`RUN_LIFECYCLE_TRANSITIONS`, `TERMINAL_RUN_STATES`, and
`NONTERMINAL_RUN_STATES` remain available through `orchestrator.graph.commands`
for existing graph/runtime callers. They now resolve from the lifecycle owner.
The primitive exports from slice 12 remain unchanged. No direct compatibility
export for the removed private `_commands.py` aliases was retained because
13a explicitly removes those obsolete aliases.

Evidence: the pre-edit caller search covered `_commands.py`,
`commands/lifecycle.py`, `commands/__init__.py`, the graph facade, command
models, graph runtime callers, and the Commands/public-export tests. The
implementation move map and post-edit ownership inspection confirmed that
the registry remains exhaustive for the same commands, lifecycle bodies are
absent from `_commands.py`, and no 13b+ family logic moved. Completion evidence
is:

* Pre-edit Commands baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q tests/unit/test_graph_commands.py tests/unit/test_graph_runner_boundary_commands.py tests/unit/test_graph_public_exports.py tests/integration/test_graph_controller_transactions.py` — 313 passed in 3.87s.
* Pre-edit ten-file projection/replay baseline — the full `--run-slow -n 0`
  closure from `AGENTS.md` — 809 passed in 8.88s.
* Post-edit Commands group — the same command — 313 passed in 4.22s.
* Post-edit ten-file projection/replay closure — the same `--run-slow -n 0`
  command — 809 passed in 10.38s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python examples/recovery/deterministic_lifecycle.py` — passed; graph/workflow completed, exact candidate readback, seven finalized executions, zero active leases/processes, and zero pending outbox items.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/__init__.py src/orchestrator/graph/commands/lifecycle.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/__init__.py src/orchestrator/graph/commands/lifecycle.py` — 3 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/__init__.py src/orchestrator/graph/commands/lifecycle.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/__init__.py src/orchestrator/graph/commands/lifecycle.py` — passed.
* `git diff --check` — passed.
* Direct registry ownership check — all eight lifecycle/heartbeat handlers
  resolve to `orchestrator.graph.commands.lifecycle`.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,493 passed, 5 skipped,
  13 failed in 78.64s. The failures are the inherited 08h callback failure
  plus the same twelve environment-only failures listed below.

Unresolved failures or blocked decisions: no 13a-specific issues. Preserve
the known inherited 08h callback failure and twelve environment-only failures;
the default gate reproduced them unchanged:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the
  inherited 08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures:
  `test_reclaim_stale_child_terminates_verified_real_process_group`,
  `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`,
  `test_uv_installs_project_only_dependency_inside_disposable_environment`,
  `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and
  the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases:
  `test_cli_legacy_run_needs_only_run_response`,
  `test_cli_present_empty_node_states_is_complete`,
  `test_cli_missing_malformed_or_wrong_run_graph_is_partial`,
  `test_cli_truncated_node_states_is_partial`,
  `test_cli_empty_or_malformed_failed_node_evidence_is_partial`,
  `test_cli_rejects_wrong_run_response_identity`,
  `test_cli_caps_node_reads_at_ten`, and
  `test_cli_rejects_oversized_run_response`.

Next slice ID and any path changes it needs: `13b — Move seed, schedule,
reconcile and repair implementations`. Do not start 13b or any later slice in
this task.

## Slice 13b handoff

Status and source revision/worktree: complete; current `main` worktree is
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`13b` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–13a changes were preserved. Slices 13c and later were
untouched.

Old owner -> new owner (symbols and paths):

* `_apply_seed_compiled_events`, `_validated_edge_payload`, and
  `_validated_seed_output_record_payload` moved from
  `src/orchestrator/graph/_commands.py` to
  `src/orchestrator/graph/commands/schedule.py`.
* `_apply_schedule_tick`, `_append_node_deferred_if_changed`,
  `_dead_input_from_readiness`, `_retry_backoff_deferred_reason`,
  `_next_lease_generation`, `_expired_lease_events`,
  `_expired_active_lease_ids`, `_lease_is_expired`, `_node_schedule_info`,
  `_node_creation_position`, and `_required_edges_for_node` moved to the
  schedule family module.
* `_apply_reconcile`, `_repair_events`, `source_repair_events`,
  `_project_with_events`, and `_dedupe_repair_events` moved to the schedule
  family module. Callback and patch command paths now call the named schedule
  owner for source-triggered repair reconciliation.
* Snapshot selection helpers used only by scheduling moved to
  `commands/schedule.py`. Resource-claim normalization, failure-recovery
  policy, and planner-session helpers that remain shared with callback/boundary
  code retain one named entry point in `_commands.py`; schedule imports those
  shared helpers without duplicating their implementations.

Production callers migrated; old bodies/aliases removed: `COMMAND_SPECS`,
payload models, and `apply_command` validation remain in
`src/orchestrator/graph/commands/__init__.py`. The `seed_compiled_events`,
`schedule_tick`, and `reconcile` registry entries resolve directly to
`orchestrator.graph.commands.schedule`. The old seed, schedule, reconcile, and
repair coordinator bodies plus `apply_seed_compiled_events`,
`apply_schedule_tick`, and `apply_reconcile` aliases were removed from
`_commands.py`. Deterministic ordering, expiry handling, retry backoff, lease
generation/IDs, event order and payload serialization, rejection details, and
public command exports were preserved.

Compatibility exports retained, with callers/reason: the typed command
registry, payload models, `COMMAND_SPECS`, `apply_command`, and existing
`orchestrator.graph` / `orchestrator.graph.commands` exports remain unchanged.
Named shared repair/claim/session helpers in `_commands.py` remain available
to the callback and boundary implementations that still own those behaviors;
no legacy schedule-family handler alias remains there.

Evidence: the pre-edit caller/export search covered `_commands.py`,
`commands/schedule.py`, `commands/__init__.py`, the graph facade, command
models, callback/patch callers, and all schedule/reconcile/repair tests. The
move map and post-edit ownership search confirmed that the registry remains
exhaustive, schedule-family handlers resolve to the schedule module, old
handler bodies and aliases are absent from `_commands.py`, and no 13c+ handler
was moved.

Completion evidence is:

* Pre-edit Commands baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q tests/unit/test_graph_commands.py tests/unit/test_graph_runner_boundary_commands.py tests/unit/test_graph_public_exports.py tests/integration/test_graph_controller_transactions.py` — 313 passed.
* Pre-edit ten-file projection/replay baseline — the full `--run-slow -n 0`
  closure from `AGENTS.md` — 809 passed.
* Post-edit Commands group — the same command — 313 passed in 9.25s.
* Post-edit ten-file projection/replay closure — the same `--run-slow -n 0`
  command — 809 passed in 14.41s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python examples/recovery/deterministic_lifecycle.py` — passed; graph/workflow completed, exact candidate readback, seven finalized executions, zero active leases/processes, zero owned processes, and zero pending outbox items.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/schedule.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/schedule.py` — 2 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/schedule.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/schedule.py` — passed.
* Direct registry ownership check — `seed_compiled_events`, `schedule_tick`, and `reconcile` all resolve to `orchestrator.graph.commands.schedule`; legacy aliases are absent from `_commands.py`; 13c+ handler ownership is unchanged.
* `git diff --check` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,493 passed, 5 skipped, 13 failed in 152.01s. The failures are the inherited 08h callback failure plus the same twelve environment-only failures listed below.

Unresolved failures or blocked decisions: no 13b-specific issues. Preserve
the known inherited 08h callback failure and twelve environment-only failures;
the final full-suite gate reproduced them unchanged:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the
  inherited 08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures:
  `test_reclaim_stale_child_terminates_verified_real_process_group`,
  `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`,
  `test_uv_installs_project_only_dependency_inside_disposable_environment`,
  `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and
  the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases:
  `test_cli_legacy_run_needs_only_run_response`,
  `test_cli_present_empty_node_states_is_complete`,
  `test_cli_missing_malformed_or_wrong_run_graph_is_partial`,
  `test_cli_truncated_node_states_is_partial`,
  `test_cli_empty_or_malformed_failed_node_evidence_is_partial`,
  `test_cli_rejects_wrong_run_response_identity`,
  `test_cli_caps_node_reads_at_ten`, and
  `test_cli_rejects_oversized_run_response`.

## Slice 13c handoff

Status and source revision/worktree: implementation extracted and production-wired;
completion remains pending because the required FR-14 acceptance test is blocked
before join/final-gate evaluation. The current worktree is based on source
revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices `01`–`13c`
and the review/progress changes uncommitted. Existing UI, documentation, and
08a–13b changes were preserved. Slices 13d and later were untouched.

Old owner -> new owner (symbols and paths):

* `_apply_evaluate_join` and `_join_source_record_ids` moved from
  `src/orchestrator/graph/_commands.py` to
  `src/orchestrator/graph/commands/records.py`.
* `_apply_evaluate_final_gate` and `_maybe_release_lease` moved from
  `src/orchestrator/graph/_commands.py` to
  `src/orchestrator/graph/commands/records.py`.
* `_semantic_final_gate_blockers`,
  `authoritative_batch_verification_report_ids`,
  `_corrective_batch_report_supersedes_region`,
  `_runtime_batch_report_topology_valid`, `_runtime_audit_topology_valid`, and
  `_record_terminal_value` moved to the named policy owner
  `src/orchestrator/graph/commands/final_gate_policy.py`.

Production callers migrated; old bodies/aliases removed: `COMMAND_SPECS`,
payload models, and `apply_command` validation remain in
`src/orchestrator/graph/commands/__init__.py`. The `evaluate_join` and
`evaluate_final_gate` registry entries resolve directly to
`orchestrator.graph.commands.records`. The public
`authoritative_batch_verification_report_ids` helper remains available through
`orchestrator.graph.commands` and `orchestrator.graph`, now resolving to the
named final-gate policy owner. No scheduler, projection storage, event order,
serialization, rejection details, ID/clock consumption, or replay behavior was
redesigned.

Compatibility exports retained, with callers/reason: command payload models,
`COMMAND_SPECS`, `apply_command`, and the existing graph/commands public
exports remain unchanged. No compatibility export for the removed private
`_commands.py` join/final-gate aliases was retained because 13c removes those
obsolete aliases.

Evidence: the pre-edit caller/export search covered `_commands.py`,
`commands/records.py`, `commands/__init__.py`, the graph facade, runtime
dispatch, command models, and join/final-gate tests. Post-edit ownership search
confirmed that the old join/final-gate bodies and aliases are absent from
`_commands.py`, the registry remains exhaustive, both handlers resolve to
`orchestrator.graph.commands.records`, and the public authoritative-report
helper resolves to `orchestrator.graph.commands.final_gate_policy`.

Completion evidence:

* Pre-edit Commands baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q tests/unit/test_graph_commands.py tests/unit/test_graph_runner_boundary_commands.py tests/unit/test_graph_public_exports.py tests/integration/test_graph_controller_transactions.py` — 313 passed in 7.54s.
* Pre-edit ten-file projection/replay baseline — the full `--run-slow -n 0`
  closure from `AGENTS.md` — 809 passed in 16.28s.
* Post-edit Commands group — the same command — 313 passed in 5.75s.
* Post-edit ten-file projection/replay closure — the same `--run-slow -n 0`
  command — 809 passed in 13.30s.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python examples/recovery/deterministic_lifecycle.py` — passed; graph/workflow completed, exact candidate readback, seven finalized executions, zero active leases/processes, zero owned processes, and zero pending outbox items.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 tests/integration/test_graph_fr14_final_gate_acceptance.py` — failed twice with the same blocker before final-gate evaluation: the graph quiesced with the final-gate node still planned because its auto-verify `check_result` was blocked; the run also reported a worktree-isolation breach leaking `docs/` into the temporary repo.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/__init__.py src/orchestrator/graph/commands/records.py src/orchestrator/graph/commands/final_gate_policy.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff format --check src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/__init__.py src/orchestrator/graph/commands/records.py src/orchestrator/graph/commands/final_gate_policy.py` — 4 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/__init__.py src/orchestrator/graph/commands/records.py src/orchestrator/graph/commands/final_gate_policy.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py src/orchestrator/graph/_commands.py src/orchestrator/graph/commands/__init__.py src/orchestrator/graph/commands/records.py src/orchestrator/graph/commands/final_gate_policy.py` — passed.
* `git diff --check` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,493 passed, 5 skipped, 13 failed in 157.04s. The failures are exactly the inherited 08h callback failure plus the same twelve Darwin/sandbox or dependency-DNS environment failures listed below.

Unresolved failures or blocked decisions: 13c is not marked complete because
the required FR-14 acceptance case did not reach join/final-gate evaluation.
The failure is currently evidenced as a temporary-repo worktree-isolation and
blocked auto-verify issue, not a changed join/final-gate event sequence; no
13c-specific production assertion failed. Preserve the known inherited 08h
callback failure and twelve environment-only failures:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the
  inherited 08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures:
  `test_reclaim_stale_child_terminates_verified_real_process_group`,
  `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`,
  `test_uv_installs_project_only_dependency_inside_disposable_environment`,
  `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and
  the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases:
  `test_cli_legacy_run_needs_only_run_response`,
  `test_cli_present_empty_node_states_is_complete`,
  `test_cli_missing_malformed_or_wrong_run_graph_is_partial`,
  `test_cli_truncated_node_states_is_partial`,
  `test_cli_empty_or_malformed_failed_node_evidence_is_partial`,
  `test_cli_rejects_wrong_run_response_identity`,
  `test_cli_caps_node_reads_at_ten`, and
  `test_cli_rejects_oversized_run_response`.

Next slice ID and any path changes it needs: `13c` — resolve the FR-14
acceptance blocker before `13d — Move agent death/recovery policy`. Do not
start 13d or any later slice in this task.

## Slice 13c blocker investigation handoff

The FR-14 blocker was reproduced and traced without changing product code or
starting 13d. The required acceptance command still quiesces with
`final-gate-s-01-t-01=planned` because
`check-s-01-t-01-auto_verify-acceptance=blocked`. A real-object diagnostic
reproduction captured the durable failure record for that check:

* `error_class`: `runtime_death_recovery_required`
* `failure_class`: `infrastructure_failure`
* `reason`: `decision target does not declare its canonical routine snapshot input`
* `retryable`: `true`

The failure occurs before the check command runs. The worker completion
snapshot is valid and contains the intended untracked artifact: the durable
`runner_submission_staged` and `runner_completion_witnessed` events both record
`docs/fr14-final-gate.txt`, with a matching file fingerprint and candidate
snapshot. The check therefore never reaches `test -f`, and final-gate
evaluation is never dispatched.

The cause is outside 13c and is pre-existing in the shared dispatch path:
`src/orchestrator/graph_runtime/dispatch.py` unconditionally calls
`resolve_decision_applicability` while entering every agent execution. The
resolver requires an agent decision contract and rejects this ordinary
`kind="check"` node at
`src/orchestrator/graph/decision_support.py` with the recorded message. The
same unconditional call is present in source revision `2ba1513f1`, so the
13c move of join/final-gate command bodies did not introduce it. Fixing this
would change shared dispatch/decision behavior and belongs to a prerequisite
outside 13c.

The separate isolation warning is a test/fixture setup issue, not evidence of
a command refactor failure. `tests/integration/test_graph_fr14_final_gate_acceptance.py`
creates a standalone repository at `tmp_path/fr14-final-gate`, passes that same
path as the executor worktree, and writes the worker artifact there. The
driver consequently resolves that standalone repository as its “main”
worktree and reports the expected `docs/` leak. The smallest prerequisite for
that warning is to give the acceptance run a distinct linked execution
worktree (or otherwise establish a separate main-worktree baseline) while
preserving the isolation check; bypassing the warning is not acceptable.

Status remains `pending`; 13c is blocked on these pre-existing/shared
prerequisites and is not marked complete. No files were changed in this
investigation except this handoff. The Commands group, ten-file
projection/replay closure, deterministic lifecycle, static checks, and full
suite evidence above remain valid; the inherited 08h callback failure and
twelve environment-only failures remain unchanged. Slices 13d and later were
not started.

Final exact FR-14 rerun after this investigation:
`UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0
tests/integration/test_graph_fr14_final_gate_acceptance.py` — 1 failed in
6.89s with the same blocked auto-verify assertion and the same `docs/`
temporary-repository isolation warning. No Commands or projection rerun was
needed after the investigation because no implementation or test code changed;
the documented 313-pass Commands and 809-pass projection results remain the
current results for the unchanged 13c implementation.

## Slice 13c blocker repair — complete

This entry supersedes the pending/blocker conclusions in the two historical
13c handoffs above. The join/final-gate extraction is complete and its required
acceptance now passes. Next slice: **13d — Move agent death/recovery policy**.
No 13d implementation was started during this repair.

The reproduced failure occurred through `_run_check` → `_acknowledge_start` →
`_prompt_summary_for_node` → `_packet_type_for_context` →
`resolve_decision_applicability`, before the check command ran. The earlier
investigation's claim that checks entered `_run_agent` was incorrect: dispatch
already routed them separately.

`src/orchestrator/graph/decision_support.py` now returns non-applicability for
registered, version-1 non-agent handlers with an explicitly permitted role.
Their routine snapshot is an execution input, not an agent decision contract.
Agent contract/snapshot validation remains unchanged, and unknown kinds or
invalid constrained roles still reach the existing rejection path. Generic
node validation remains with its existing owner; this repair does not change
compiler events or remove legacy `candidate_id` fields from compiled checks.

`tests/unit/test_graph_decisions.py` adds four cases: checks bound to legacy and
decision-v1 snapshots, plus missing/invalid controller roles. The FR-14 fixture
in `tests/integration/test_graph_fr14_final_gate_acceptance.py` now uses a real
linked execution worktree, asserts the artifact exists only there, and asserts
the main checkout stays clean. It also drains the real archival maintenance
operation (ASGITransport does not start lifespan workers) and follows event
pagination headers so completion evidence beyond the first page is checked.
Only the controller's normal `.orchestrator/` store is ignored in the temporary
repository; runner artifact leakage remains observable.

Current evidence (commands use `UV_CACHE_DIR=/tmp/task-world-uv-cache`):

* Before repair, exact FR-14 acceptance reproduced the blocked check and
  worktree leakage. After repair,
  `uv run pytest --run-slow -q -n 0 tests/unit/test_graph_decisions.py tests/integration/test_graph_fr14_final_gate_acceptance.py`
  — **126 passed**. Independent validation reran FR-14 (**1 passed**) and the
  decision unit file (**125 passed**) with no findings.
* Commands group plus all ten projection closure files, using
  `uv run pytest --run-slow -n 0` — **1,129 passed** (320 Commands, 809 projection).
* Decisions group, using `uv run pytest --run-slow -n 0` — **170 passed**, before
  adding the two invalid controller-role cases covered by the final 126-pass run.
* `uv run python examples/recovery/deterministic_lifecycle.py` — passed through
  the production driver/controller/dispatcher path: completed graph and workflow,
  exact candidate readback, seven finalized executions, zero active leases,
  zero owned processes, zero pending outbox items. This is scripted infrastructure
  evidence, not a claim about small-model reliability.
* Ruff check and format check on all three changed Python files — passed;
  `uv run pyright` — zero errors/warnings; graph-projection boundary,
  module-import and signal-routing checks — passed.
* `make test` — **6,497 passed, 5 skipped, 13 failed** in 115.78s. All 13 failing
  test identities match the recorded baseline: the inherited 08h callback
  `command_binding: null` rejection and the same twelve environment-only cases
  listed in the preceding handoffs. Current environment errors are process-group
  inspection permissions, loopback bind permissions, dependency DNS, and Git
  snapshot-worktree creation permissions. No additional failing tests appeared.

Requirements R1–R3 in the current-state ledger are validated. The full suite is
**not green**; the known 08h failure and twelve environment limitations remain
unresolved and must not be reported as fixed. Existing unrelated work was
preserved; no live server, live database, runner settings, or paid model probes
were used.

## Slice 13d handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`13d` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–13c changes were preserved. Slice 13e and all later
slices were untouched.

Old owner -> new owner (symbols and paths):

* `apply_agent_died` moved from the implementation body in
  `src/orchestrator/graph/_commands.py` to
  `src/orchestrator/graph/commands/records.py`, alongside the join and
  final-gate record handlers.
* `failure_record_payload`, recovery-plan payload construction, and agent-death
  classification helpers moved to the named lower-level owner
  `src/orchestrator/graph/recovery_policy.py`.
* Schedule and boundary handlers now import the shared failure-record
  constructor from `recovery_policy.py`; they no longer depend on
  `_commands.py` for recovery policy helpers.

Production callers migrated; old bodies/aliases removed: the `agent_died`
`CommandSpec` remains unchanged and still resolves to
`orchestrator.graph.commands.records.handle_agent_died`. The old
`_apply_agent_died` body, `apply_agent_died` alias, recovery payload bodies,
and death-classification helpers were removed from `_commands.py`. Command
specifications, payload models, `apply_command` validation, handler signatures,
retry exhaustion precedence, lease revocation, deterministic clock/ID use,
event ordering/serialization, rejection details, and replay behavior remain
unchanged. No scheduler, final-gate, callback, submission, or decision command
family was redesigned.

Compatibility exports retained, with callers/reason: the public command
registry and `handle_agent_died` export remain unchanged. No public graph
facade export existed for the removed private `_commands.py` alias, so no
obsolete compatibility alias was retained.

Evidence: the pre-edit caller/export search covered `_commands.py`,
`commands/records.py`, `commands/schedule.py`, `commands/boundary.py`, the
command registry, graph-driver recovery callers, and recovery/agent-death
tests. Post-edit ownership search confirms that `_commands.py` contains no
`_apply_agent_died` body or alias, the registry remains exhaustive, and
`schedule.py`/`boundary.py` resolve shared failure payload construction through
`recovery_policy.py`.

Completion evidence:

* Pre-edit Commands baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q tests/unit/test_graph_commands.py tests/unit/test_graph_runner_boundary_commands.py tests/unit/test_graph_public_exports.py tests/integration/test_graph_controller_transactions.py` — 313 passed in 4.85s.
* Pre-edit ten-file projection/replay baseline — the full `--run-slow -n 0`
  closure from `AGENTS.md` — 809 passed in 11.21s.
* Post-edit Commands group — the same command — 313 passed in 6.89s.
* Post-edit ten-file projection/replay closure — the same `--run-slow -n 0`
  command — 809 passed in 16.12s.
* Focused recovery/agent-death tests — 31 unit tests selected from
  `test_graph_commands.py` and 12 integration/startup/outbox/driver tests —
  43 passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python examples/recovery/deterministic_lifecycle.py` — passed; graph/workflow completed, exact candidate readback, seven finalized executions, zero active leases, zero owned processes, and zero pending outbox items.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run ruff check` on all changed
  Python paths — passed; `ruff format --check` — 7 files already formatted.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pyright` — 0 errors, 0 warnings, 0 informations.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_graph_projection_boundaries.py` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_module_imports.py` on all changed 13d Python paths — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python scripts/check_signal_routing.py` on all changed 13d Python paths — passed.
* `git diff --check` — passed.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — 6,497 passed, 5
  skipped, 13 failed in 95.33s. The full-suite failures exactly match the
  inherited baseline: the 08h callback failure plus twelve environment-only
  Darwin/sandbox or dependency-DNS failures.

Unresolved failures or blocked decisions: no 13d-specific issues. Preserve
the known inherited 08h callback failure and twelve environment-only failures;
the full suite is **not green**:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the
  inherited 08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures:
  `test_reclaim_stale_child_terminates_verified_real_process_group`,
  `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`,
  `test_uv_installs_project_only_dependency_inside_disposable_environment`,
  `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and
  the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases:
  `test_cli_legacy_run_needs_only_run_response`,
  `test_cli_present_empty_node_states_is_complete`,
  `test_cli_missing_malformed_or_wrong_run_graph_is_partial`,
  `test_cli_truncated_node_states_is_partial`,
  `test_cli_empty_or_malformed_failed_node_evidence_is_partial`,
  `test_cli_rejects_wrong_run_response_identity`,
  `test_cli_caps_node_reads_at_ten`, and
  `test_cli_rejects_oversized_run_response`.

The supplemental focused run of
`tests/integration/test_graph_fr08_acceptance.py` plus
`tests/integration/test_graph_liveness_reconciliation.py` passed 23 tests and
reported two existing semantic-plan revision failures requiring a declared
`semantic_artifact` output. Those tests exercise the earlier patch/semantic
repair path, were not touched by 13d, and did not appear among the full-suite
failure identities; they remain separately unresolved rather than being
attributed to this extraction.

Next slice ID and any path changes it needs: `13e — Move callback
acknowledgement, submission, appeal, decision and support records`. Do not
start 13e or any later slice in this task.

## Slice 13e handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`13e` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–13d changes were preserved. Slice 13f and all later
slices were untouched.

Old owner -> new owner (symbols and paths):

* Callback validation and acceptance moved from
  `src/orchestrator/graph/_commands.py` to the real implementation owner
  `src/orchestrator/graph/commands/callbacks.py` as
  `apply_callback_command`, including callback payload canonicalization,
  output/file-state/verification record validation, stale/duplicate handling,
  record identity, provenance, authority, citation, and replay helpers.
* Acknowledgement, appeal, decision, decision-record construction, node usage,
  requirement revision, and support-evidence implementations moved into
  `commands/callbacks.py` with their private helper closure.
* Claim normalization, planner-session state/carryover helpers, and callback
  record validation helpers moved with the callback owner; the schedule owner
  now imports the shared claim/session helpers from `commands/callbacks.py`.

Production callers migrated; old bodies/aliases removed: the callback-family
handlers now call the implementations directly, the runner-boundary command
module imports `apply_callback_command` from `commands/callbacks.py`, and the
schedule module imports the moved shared helpers from that owner. The
`COMMAND_SPECS` registry, payload models, `apply_command` validation, handler
signatures, authorization/freshness behavior, deterministic IDs/clocks, event
order/serialization, rejection details, record identity, stale/duplicate
callback behavior, and replay behavior remain unchanged. The old callback,
acknowledgement, appeal, decision, node-usage, requirement-revision, and
support-evidence bodies and `_commands.py` aliases were removed. Gatekeeper
and cleanup handlers remain unchanged for 13f. The shared normalized
`node_created_event` helper remains in `_commands.py` because patch/recovery
implementations still use it; it is not a callback-family forwarding alias.

Compatibility exports retained, with callers/reason: the public command
registry and handler exports remain unchanged. `apply_callback_command` is
exported by `commands.callbacks` for the runner-boundary dry-run/finalization
callers; no obsolete `_commands.py` callback-family aliases remain.

Evidence: the required pre-edit baselines passed:

* Commands baseline — `tests/unit/test_graph_commands.py`,
  `tests/unit/test_graph_runner_boundary_commands.py`,
  `tests/unit/test_graph_public_exports.py`, and
  `tests/integration/test_graph_controller_transactions.py`: **313 passed**.
* Ten-file projection/replay closure baseline: **809 passed**.

Post-edit completion evidence:

* Commands group: **313 passed**.
* Ten-file projection/replay closure: **809 passed**.
* Callback/submission/appeal/decision focused tests: **94 passed**.
* Caller-derived focused tests: **230 passed, 40 skipped**.
* Deterministic lifecycle: passed; graph/workflow completed, exact candidate
  readback, seven finalized executions, no active leases/processes, and no
  pending outbox items.
* FR-14 acceptance collection: **1 skipped** by its environment marker; the
  completed 13c repair remains preserved and deterministic lifecycle continues
  to pass.
* Ruff check and format, Pyright (**0 errors, 0 warnings, 0 informations**),
  projection boundary, module-import, signal-routing, and `git diff --check`:
  passed.
* Full suite: **6,497 passed, 5 skipped, 13 failed**. The failures exactly
  match the inherited baseline: the 08h callback failure plus twelve
  environment-only Darwin/sandbox or dependency-DNS failures.

Unresolved failures or blocked decisions: no 13e-specific issues. Preserve
the known inherited 08h callback failure and twelve environment-only failures;
the full suite is **not green**:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the
  inherited 08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures:
  `test_reclaim_stale_child_terminates_verified_real_process_group`,
  `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`,
  `test_uv_installs_project_only_dependency_inside_disposable_environment`,
  `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and
  the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases:
  `test_cli_legacy_run_needs_only_run_response`,
  `test_cli_present_empty_node_states_is_complete`,
  `test_cli_missing_malformed_or_wrong_run_graph_is_partial`,
  `test_cli_truncated_node_states_is_partial`,
  `test_cli_empty_or_malformed_failed_node_evidence_is_partial`,
  `test_cli_rejects_wrong_run_response_identity`,
  `test_cli_caps_node_reads_at_ten`, and
  `test_cli_rejects_oversized_run_response`.

The supplemental focused run of
`tests/integration/test_graph_fr08_acceptance.py` plus
`tests/integration/test_graph_liveness_reconciliation.py` remains at the
earlier baseline: 23 tests passed and two existing semantic-plan revision
failures require a declared `semantic_artifact` output. Those failures are
unrelated to 13e and remain separately unresolved.

Next slice ID and any path changes it needs: `13f — Move gatekeeper/cleanup
record handling`. Do not start 13f or any later slice in this task.

## Slice 13f handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`13f` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–13e changes were preserved. Slice 13g and all later
slices were untouched.

Old owner -> new owner (symbols and paths):

* Gatekeeper verdict recording moved from
  `src/orchestrator/graph/_commands.py` to
  `src/orchestrator/graph/commands/callbacks.py` as
  `apply_record_gatekeeper_verdicts`, including residue validation, verdict
  normalization, cost accounting, secret cleanup requests, and deterministic
  event construction.
* Cleanup record acceptance moved from `_commands.py` to the callback owner as
  `apply_record_cleanup_applied`, including cleanup evidence, superseding
  FileStateRecord validation, secret-path exclusion, replay identity, and
  idempotent recovery after a side effect has already created the superseding
  record.
* Managed runner snapshot cleanup completion moved from `_commands.py` to
  `src/orchestrator/graph/commands/boundary.py` as the registered
  `handle_record_managed_snapshot_cleanup_applied` implementation, retaining
  full snapshot/lease ownership validation and duplicate completion behavior.

Production callers migrated; old bodies/aliases removed: the callback and
boundary handlers now invoke their local owners directly. The gatekeeper,
cleanup, and managed snapshot cleanup implementations, private helpers, and
`_commands.py` aliases/imports were removed. `COMMAND_SPECS`, payload models,
`apply_command` validation, public handler exports, command authorization,
cleanup evidence, deterministic IDs/clocks, event order, serialization, and
idempotency remain intact. The projection append path retains the Git identity
for the generic audit copy of a file-state cleanup record so the existing
`cleanup_applied` → `output_record_accepted` → `file_state_accepted` sequence
replays as one immutable record instead of conflicting.

Compatibility exports retained, with callers/reason: the public command
registry and handler exports remain unchanged. No obsolete `_commands.py`
gatekeeper or cleanup implementation aliases remain.

Evidence: the required pre-edit baselines passed:

* Commands baseline — **320 passed**.
* Ten-file projection/replay closure baseline — **809 passed**.
* `rg` caller/export search identified the callback and boundary registry
  owners plus gatekeeper, managed-cleanup, outbox crash-point, file-state, and
  FR-15 focused coverage.

Post-edit completion evidence:

* Commands group: **320 passed**.
* Ten-file projection/replay closure: **809 passed**.
* Gatekeeper/cleanup focused coverage: **124 passed**; the cleanup crash-point,
  gatekeeper flow, managed snapshot cleanup, file-state boundary, and explicit
  FR-15 cleanup tests pass.
* Deterministic lifecycle: passed through the production driver/controller/
  dispatcher path with seven finalized executions, exact candidate readback,
  no active leases/processes, and no pending outbox items.
* Ruff check and format, Pyright (**0 errors, 0 warnings, 0 informations**),
  projection-boundary, module-import, signal-routing, and `git diff --check`:
  passed.
* Full suite: **6,497 passed, 5 skipped, 13 failed** in the current
  environment, matching the inherited baseline.

Unresolved failures or blocked decisions: no 13f-specific cleanup or
gatekeeper failures remain. Preserve the known inherited 08h callback failure,
twelve environment-only failures, and two FR08 semantic-plan failures:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — the
  inherited 08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures:
  `test_reclaim_stale_child_terminates_verified_real_process_group`,
  `test_reclaim_stale_child_refuses_when_zombie_leader_has_live_group_member`,
  `test_uv_installs_project_only_dependency_inside_disposable_environment`,
  `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`, and
  the eight `tests/integration/test_recovery_run_diagnostic_cli.py` cases:
  `test_cli_legacy_run_needs_only_run_response`,
  `test_cli_present_empty_node_states_is_complete`,
  `test_cli_missing_malformed_or_wrong_run_graph_is_partial`,
  `test_cli_truncated_node_states_is_partial`,
  `test_cli_empty_or_malformed_failed_node_evidence_is_partial`,
  `test_cli_rejects_wrong_run_response_identity`,
  `test_cli_caps_node_reads_at_ten`, and
  `test_cli_rejects_oversized_run_response`.
* The supplemental FR08 run remains at **23 passed and 2 failed**; the two
  existing semantic-plan revision failures require a declared
  `semantic_artifact` output and are unrelated to 13f.
* The broader focused FR-15 retry test
  `tests/integration/test_graph_fr15_acceptance.py::test_fr15_rejected_file_state_revokes_write_lease_and_retries_cleanly`
  still receives a 503 `read_model_unavailable` response from
  `/graph/final-blockers` after the graph/outbox run completes. This is a
  separate read-model/runtime issue; the explicit 13f cleanup acceptance and
  all cleanup crash-point/idempotency tests pass.

Next slice ID and any path changes it needs: `13g — Move patch application and
patch event helpers`. Do not start 13g or any later slice in this task.

## Slice 13g handoff

Slice ID and title: `13g — Move patch application and patch event helpers`

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`13g` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–13f changes were preserved. Slice 14a and all later
slices were untouched.

Old owner -> new owner (symbols and paths):

* Patch application moved from
  `src/orchestrator/graph/_commands.py` to
  `src/orchestrator/graph/commands/patches.py` as
  `apply_patch_command`, including run-state/paused-human authority checks,
  macro expansion, reliable-plan authority stamping, patch validation
  ordering, rejection budgets, carryover validation, and source-repair event
  composition.
* Patch rejection, request-record, carryover, reliable-plan authority, and
  patch-operation event helpers moved to `commands/patches.py`.
* `node_created_event` and `input_bound_events_for_edge` now belong to the
  patch-event owner and are used by the callback/boundary/recovery callers.

Production callers migrated; old bodies/aliases removed: the command registry,
runner boundary handlers, callback handlers, and recovery terminalization
callers now resolve patch behavior through `commands/patches.py`. The old
patch implementation bodies and `apply_patch_command` alias were removed from
`_commands.py`. `COMMAND_SPECS`, payload models, `apply_command` validation,
public command exports, deterministic IDs/clocks, event ordering and
serialization, authority checks, invalid-patch handling, rejection budgets,
and diagnostic order remain intact. The patch validator remains authoritative
and was not redesigned; its direct tests remain independent.

Compatibility exports retained, with callers/reason: `apply_patch_command`,
`node_created_event`, `input_bound_events_for_edge`, and
`reliable_plan_proposal_rejection_limit` are exported by their new patch owner
and consumed through the command package's existing registry/handler wiring.

Evidence:

* Pre-edit baselines — Commands group **313 passed**; ten-file
  projection/replay closure **809 passed**.
* Post-edit Commands group — **313 passed**.
* Post-edit ten-file projection/replay closure — **809 passed**.
* Patch/rejection focused coverage — **165 passed, 1 deselected** after
  excluding the inherited 08h callback test; this includes
  `tests/unit/test_patch_validator.py`, patch/event payload tests, callback
  patch payloads, and recovery rejection evidence.
* `uv run python examples/recovery/deterministic_lifecycle.py` — passed;
  graph/workflow completed, exact candidate readback, seven finalized
  executions, zero active leases/processes, zero owned processes, and zero
  pending outbox items.
* Ruff check and format check on changed 13g Python paths — passed;
  Pyright — **0 errors, 0 warnings, 0 informations**.
* Projection-boundary, module-import, signal-routing, and `git diff --check`
  checks — passed.
* Full suite — **6,497 passed, 5 skipped, 13 failed**, matching the recorded
  failure baseline.

Unresolved failures or blocked decisions: no 13g-specific issues remain.
Preserve the known inherited 08h callback failure, twelve environment-only
failures, two FR08 semantic-plan failures, and the separate FR15 read-model
503:

* `tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller` — inherited
  08h `construct_reliable_plan_region` validation rejects
  `command_binding: null` before submit dispatch.
* Twelve environment-only Darwin/sandbox or dependency-DNS failures remain
  unchanged: two process-group inspection cases, two disposable-uv/Git gate
  cases, and the eight recovery diagnostic CLI cases whose loopback server
  cannot bind in this environment.
* The supplemental FR08 run still has **23 passed and 2 failed** because the
  two existing semantic-plan revision cases require a declared
  `semantic_artifact` output; they are unrelated to 13g.
* The broader FR15 retry test still receives a 503 `read_model_unavailable`
  response from `/graph/final-blockers` after the graph/outbox run completes;
  this remains a separate read-model/runtime issue.
* The caller sweep also reproduces two planner-session fixture failures where
  worker nodes omit the required `objective` field. They are unrelated to the
  moved patch ownership and were not part of the documented full-suite
  baseline or 13g acceptance.

Next slice ID and any path changes it needs: `14a — Finish command ownership`.
Do not start 14a or any later slice in this task.

## Slice 14a handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`14a` and the review/progress changes uncommitted. Existing UI,
documentation, and 08a–13g changes were preserved. Slice 14b and all later
slices were untouched.

Old owner -> new owner (symbols and paths):

* The residual schedule/recovery helper closure moved from the deleted
  `src/orchestrator/graph/_commands.py` into the real schedule owner,
  `src/orchestrator/graph/commands/schedule.py`: check-result status
  normalization, failed-check and failed-verification recovery events,
  passed-check and passed-verification terminalization, no-successor recovery
  terminal failure, recovery-lineage traversal, final-check reachability, and
  the associated projection/query helpers.
* `commands/boundary.py` was audited explicitly; it has no `_commands.py`
  import and resolves shared failure-record policy through
  `graph/recovery_policy.py`, patch behavior through `commands/patches.py`,
  and callback behavior through `commands/callbacks.py`.

Production callers migrated; old bodies/aliases removed: `commands/schedule.py`
now calls its local underscored helper owners directly. The six former
`_commands.py` forwarding aliases were removed. `COMMAND_SPECS` remains the
same exhaustive 34-command registry, and every handler resolves to one of the
family owners (`lifecycle`, `schedule`, `callbacks`, `boundary`, `patches`, or
`records`). Handler signatures, payload models, `apply_command` validation,
event order/serialization, ID/clock consumption, and invocation plumbing were
not changed; 14b was not started.

Compatibility exports retained, with callers/reason: no public compatibility
export from `_commands.py` was found in tests, examples, or production code.
The only production import was `commands/schedule.py`; the one test that
inspected the legacy source file now inspects the schedule owner. No
`_commands.py` imports remain, and the legacy implementation module was
removed.

Evidence:

* Pre-edit Commands baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run
  pytest -q tests/unit/test_graph_commands.py
  tests/unit/test_graph_runner_boundary_commands.py
  tests/unit/test_graph_public_exports.py
  tests/integration/test_graph_controller_transactions.py` — **313 passed**.
* Pre-edit ten-file projection/replay closure — `uv run pytest --run-slow -q
  -n 0` over the ten closure files from `AGENTS.md` — **809 passed**.
* Post-edit Commands group — **313 passed**.
* Post-edit ten-file projection/replay closure — **809 passed**.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python
  examples/recovery/deterministic_lifecycle.py` — passed through the
  production driver/controller/dispatcher path with seven finalized
  executions, exact candidate readback, zero active leases, zero owned
  processes, and zero pending outbox items.
* Joined reliable-plan qualification —
  `tests/integration/test_reliable_plan_product_path_qualification.py
  -k test_joined_decision_v1_correction_and_failure_cases_are_bounded` —
  **1 passed, 9 deselected** in 174.34s.
* Registry audit — **34** command specs; all handler modules resolve to the
  six family owners above; no `_commands.py` imports remain.
* Ruff check/format, Pyright (**0 errors, 0 warnings, 0 informations**),
  projection-boundary, module-import, signal-routing, `git diff --check`, and
  legacy-module absence checks — passed.

Unresolved failures or blocked decisions: no 14a-specific issues remain.
Preserve the documented baseline failures accurately: the inherited 08h
callback `command_binding: null` failure; twelve Darwin/sandbox or
dependency-DNS environment-only failures; two FR08 semantic-plan revision
failures requiring declared `semantic_artifact` output; the separate FR15
read-model `503 read_model_unavailable`; and two planner-session fixture
failures where worker nodes omit the required `objective` field. These are
unrelated to 14a and were not changed or attributed to this ownership move.

Next slice ID and any path changes it needs: `14b — Simplify command
invocation plumbing`. Do not start 14b or any later slice in this task.

## Slice 14b handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`14b` and the review/progress changes uncommitted. Existing UI,
documentation, the completed 13c repair, and 08a–14a changes were preserved.
Slice 15a and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* The repeated eight-argument `ApplyCommandHandler` protocol in
  `src/orchestrator/graph/command_models.py` and the registry dispatch in
  `src/orchestrator/graph/commands/__init__.py` now use the typed immutable
  `CommandInvocation` model. It contains the projection, event inputs,
  command identity, authority context, event factory, clock, and ID generator;
  it contains no cached applicability or authorization decisions.
* All 34 explicitly registered handlers in `commands/lifecycle.py`,
  `commands/schedule.py`, `commands/callbacks.py`, `commands/boundary.py`,
  `commands/patches.py`, and `commands/records.py` now accept exactly
  `(invocation, payload)`. Command-specific Pydantic payload validation and
  handler bodies remain separate and unchanged in behavior.

Production callers migrated; old plumbing removed: `apply_command` retains its
existing public seven-argument signature and now constructs one invocation
after command lookup. The registry calls handlers directly through the new
protocol; no adapter or temporary second dispatch protocol remains. Public
`CommandInvocation` exports were added through `orchestrator.graph` and the
command model surface. `GraphCommandContext` and `PatchCommandContext` remain
the authority-bearing inputs, including the submit-patch context check and
rejection-limit behavior.

Evidence:

* Pre-edit Commands baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run
  pytest -q tests/unit/test_graph_commands.py
  tests/unit/test_graph_runner_boundary_commands.py
  tests/unit/test_graph_public_exports.py
  tests/integration/test_graph_controller_transactions.py` — **313 passed**.
* Pre-edit ten-file projection/replay closure — `uv run pytest --run-slow -q
  -n 0` over the ten closure files from `AGENTS.md` — **809 passed**.
* Post-edit Commands group — **313 passed**.
* Post-edit ten-file projection/replay closure — **809 passed**.
* Public export and invocation-protocol tests — **8 passed** with
  `uv run pytest --run-slow -q tests/unit/test_graph_public_exports.py`.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run python
  examples/recovery/deterministic_lifecycle.py` — passed through the
  production driver/controller/dispatcher path with seven finalized
  executions, exact candidate readback, zero active leases, zero owned
  processes, and zero pending outbox items.
* Joined reliable-plan qualification —
  `uv run pytest --run-slow -q
  tests/integration/test_reliable_plan_product_path_qualification.py -k
  test_joined_decision_v1_correction_and_failure_cases_are_bounded` —
  **1 passed** in 207.19s.
* Registry audit — **34** command specs; every registered handler has the
  `(invocation, payload)` signature; no old shared handler signature remains.
* Ruff check/format, Pyright (**0 errors, 0 warnings, 0 informations**),
  projection-boundary, module-import, signal-routing, `git diff --check`, and
  legacy-module absence checks — passed.

Unresolved failures or blocked decisions: no 14b-specific issues remain.
Preserve the documented baseline failures accurately: the inherited 08h
callback `command_binding: null` failure; twelve Darwin/sandbox or
dependency-DNS environment-only failures; two FR08 semantic-plan failures
requiring declared `semantic_artifact` output; the separate FR15 read-model
`503 read_model_unavailable`; and planner-session fixture failures where
worker nodes omit the required `objective` field. These are unrelated to 14b
and were not changed or attributed to this invocation refactor.

Next slice ID and any path changes it needs: `15a — Move graph API schemas`.
Do not start 15a or any later slice in this task.

## Slice 15a handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`15a` and the review/progress changes uncommitted. Existing UI,
documentation, the completed 13c repair, and 08a–14b changes were preserved.
Slice 15b and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* Graph HTTP request/response models and their validation aliases moved from
  `src/orchestrator/api/routers/graph.py` to
  `src/orchestrator/api/schemas/graph.py`.
* `src/orchestrator/api/schemas/__init__.py` now exposes the moved graph schema
  models as public API-schema imports.
* `src/orchestrator/api/routers/graph.py` retains presenter, query, route, and
  compatibility-import responsibilities. It imports the moved models, so
  existing `orchestrator.api.routers.graph` callers retain their symbols.
* `PydanticCollectionContract` remains owned by `graph_runtime.store` and is
  used as schema metadata; no HTTP response model was moved into graph/runtime.

Production callers migrated; old schema bodies removed: all 49 graph API
schema classes and the graph validation aliases are defined in the API schema
module. Route registration, route names, presenter/query behavior, response
fields/defaults, validation constraints, and HTTP error behavior remain in
place. No new routes, model renames, validation changes, or persistence changes
were introduced.

Compatibility exports retained, with callers/reason: the moved model names are
explicitly imported by `api.routers.graph`, preserving direct router-module
imports used by `tests/unit/test_graph_decision_request_schema.py`,
`tests/unit/test_graph_patch_request_schema.py`, and the graph router helpers.
The same models are also exported through `orchestrator.api.schemas`.

Evidence:

* Pre-edit Reads group — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest
  -q tests/integration/test_graph_api.py
  tests/integration/test_graph_scheduler_api.py
  tests/integration/test_graph_decisions_api.py
  tests/integration/test_graph_file_state_report_api.py` — **23 passed**.
* Pre-edit focused projection tests — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest -q tests/unit/test_graph_api_projection.py` — **16 passed**.
* Post-edit Reads group — same command — **23 passed**.
* Post-edit focused projection tests — same command — **16 passed**.
* AST compatibility audit — all **49 moved schema class bodies are identical**
  to the pre-edit router definitions.
* Router compatibility import audit — moved models imported from both
  `orchestrator.api.routers.graph` and `orchestrator.api.schemas` resolve to
  the same classes.
* Ruff check and format on the three changed Python paths — passed.
* Pyright — **0 errors, 0 warnings, 0 informations**.
* Projection-boundary, module-import, signal-routing, and `git diff --check` —
  passed.

Unresolved failures or blocked decisions: no 15a-specific issues remain.
Preserve the documented baseline failures accurately: the inherited 08h
callback `command_binding: null` failure; twelve Darwin/sandbox or
dependency-DNS environment-only failures; two FR08 semantic-plan failures
requiring declared `semantic_artifact` output; the separate FR15 read-model
`503 read_model_unavailable`; and planner-session fixture failures where
worker nodes omit the required `objective` field. These remain unrelated to
15a. The full suite was not rerun for this schema-only move.

Next slice ID and any path changes it needs: `15b — Unify region presentation`.
Do not start 15b or any later slice in this task.

## Slice 15b handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`15b` and the review/progress changes uncommitted. Existing UI,
documentation, the completed 13c repair, and 08a–15a changes were preserved.
Slice 16a and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* The duplicate `_region_snapshot_response_fields` mapping in
  `src/orchestrator/api/routers/graph.py` and `_region_snapshot_payload` mapping
  in `src/orchestrator/graph_runtime/store.py` now have one owner:
  `region_snapshot_representation` in
  `src/orchestrator/graph/region_presentation.py`.
* The pure owner accepts the immutable
  `TaskRegionSnapshotAuthorityProjection` returned by the public
  `task_region_snapshot_authority_view` query and preserves the exact
  `accepted_snapshot`, `current_candidate_snapshot`, and ordered
  `rejected_snapshots` JSON mapping, including omitted optional fields and the
  explicit empty/null representation for missing authority.

Production callers migrated; old bodies/aliases removed: both API projection
region builders and node-detail snapshot authority readback call the graph
owner. Archival region-row construction and node-detail summary maintenance in
`GraphEventStore` call the same owner. HTTP response wrapping remains in
`api` (`GraphRegionResponse`/`GraphRegionsResponse`), while runtime storage
continues to apply its existing bounded archival and metadata logic. No
request-time full replay or projection-storage access was added.

Compatibility exports retained, with callers/reason:
`region_snapshot_representation` is exported through `orchestrator.graph` so
the API router and graph runtime use the public graph boundary. No API response
model or runtime storage model moved, and no old private mapping alias remains.

Evidence:

* Pre-edit focused Reads/API baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest -q tests/integration/test_graph_api.py
  tests/integration/test_graph_scheduler_api.py
  tests/integration/test_graph_decisions_api.py
  tests/integration/test_graph_file_state_report_api.py
  tests/unit/test_graph_api_projection.py` — **39 passed** (23 Reads/API
  tests and 16 focused projection tests).
* Post-edit exact Reads group plus named unit — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py
  tests/unit/test_graph_api_projection.py` — **103 passed**.
* The named `tests/unit/test_graph_api_projection.py` selection passed with
  **18 tests**, including representation field-order, omission, and rejected-
  snapshot-order regressions.
* Changed Python Ruff check and format check — passed; Pyright — **0 errors,
  0 warnings, 0 informations**.
* Projection-boundary checker, module-import checker, signal-routing checker,
  and `git diff --check` on the changed paths — passed.
* No-commit completion gate — `UV_CACHE_DIR=/tmp/task-world-uv-cache make test`
  — **6,498 passed, 5 skipped, 14 failed**. The 12 documented environment
  failures and inherited callback failure remain; one additional pre-existing
  command-handler introspection failure from the earlier 14b invocation
  plumbing is unrelated to 15b.

Unresolved failures or blocked decisions: no 15b-specific issues remain.
Preserve the documented baseline failures accurately: the inherited 08h
callback `command_binding: null` failure; twelve Darwin/sandbox or
dependency-DNS environment-only failures; two FR08 semantic-plan revision
failures requiring declared `semantic_artifact` output; the separate FR15
read-model `503 read_model_unavailable`; and planner-session fixture failures
where worker nodes omit the required `objective` field. The full default gate
also reproduces the pre-existing 14b command-handler introspection failure
(`test_each_registered_handler_accepts_its_concrete_payload_model`), which
fails because that historical test still assumes the old handler parameter
layout. None is caused by 15b.

Next slice ID and any path changes it needs: `16a — Extract bounded presenters
by view: topology and regions`. Do not start 16a or any later slice in this
task.

## Slice 16a handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`16a` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, and 15a–15b changes were
preserved. Slice 16b and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* The bounded topology and region response shaping moved from inline route code
  and the deleted event/projection/view response builders in
  `src/orchestrator/api/routers/graph.py` to the API-owned presenter module
  `src/orchestrator/api/presenters/graph.py`.
* `present_graph_topology` and `present_graph_regions` own the shared bounded
  response construction. Event, projection, and stored-view inputs normalize
  into those functions. The event adapters remain only for the existing unit
  tests and compatibility helpers, which are the caller-search evidence for an
  offline replay path.

Production callers migrated; old bodies/aliases removed: the topology and
regions HTTP routes retain read-model access, expected-position and stale-model
error handling, archival metadata unpacking, and HTTP response wrapping, then
call the shared API presenter. The former router-local event, projection, and
view builders were removed. The top-level `orchestrator.api` compatibility
helpers now delegate to the same event adapters rather than retaining another
implementation. No query, persistence, SQL/decode path, byte budget, cursor,
ordering, truncation, omission, or full-checkpoint behavior changed.

Compatibility exports retained, with callers/reason: `build_graph_topology_response`
and `build_graph_regions_response` remain top-level API compatibility aliases
for offline event callers; new tests and bounded production routes use the
explicit presenter exports. No runtime module imports API response models.

Evidence:

* Pre-edit required Reads/topology/region baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py
  tests/unit/test_graph_api_projection.py` — **103 passed**.
* Post-edit required Reads/topology/region suite — same command — **103 passed**;
  focused presenter additions are included in the unit file.
* Focused presenter/unit check — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest -q tests/unit/test_graph_api_projection.py` — **20 passed**.
* Ruff check and format on changed Python — **passed**; Pyright — **0 errors,
  0 warnings, 0 informations**.
* Projection-boundary, module-import, signal-routing, and `git diff --check`
  checks — **passed**.

Unresolved failures or blocked decisions: no 16a-specific issues remain. The
known broader baseline remains: inherited 08h callback `command_binding: null`
failure; twelve Darwin/sandbox or dependency-DNS environment-only failures;
the pre-existing 14b command-handler introspection failure; two FR08
semantic-plan failures requiring declared `semantic_artifact` output; the
separate FR15 read-model `503 read_model_unavailable`; and planner-session
fixture failures where worker nodes omit the required `objective` field.

Next slice ID and any path changes it needs: `16b — Extract bounded presenters
by view: scheduler, leases and decisions`. Do not start 16b or any later slice
in this task.

## Slice 16b handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`16b` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, and 15a–16a changes were
preserved. Slice 16c and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* Bounded scheduler, lease, and decision response shaping moved from the
  route-local builders in `src/orchestrator/api/routers/graph.py` to the
  API-owned presenter module `src/orchestrator/api/presenters/graph.py`.
* `present_graph_scheduler` and `present_graph_decisions` own normalized
  response construction. Their event and stored-snapshot adapters normalize
  into the same presenter logic; persisted snapshot collection metadata is
  decoded by the presenter without changing the read model.
* `src/orchestrator/api/routers/graph.py` retains read-model access, missing or
  stale read-model error handling, command/response route orchestration, and
  compatibility aliases only. The scheduler and decision routes call the
  presenter directly.

Production callers migrated; old bodies removed: the scheduler and decision
event/projection response builders were removed from the router. Existing
API-level `build_scheduler_view_response*` and
`build_decision_view_response*` compatibility helpers delegate to the shared
presenter, and the offline event adapters remain only for compatibility and
profiling callers. No generic renderer was introduced. Full runtime
checkpoints remain separate from bounded API snapshots; SQL, decode, byte,
cursor, expected-position, omission, ordering, truncation, and stale-read
behavior remain unchanged.

Compatibility exports retained, with callers/reason: presenter functions are
exported through `orchestrator.api.presenters` and `orchestrator.api`; the
existing `build_*_view_response` names remain available through
`orchestrator.api` and the router compatibility surface for existing offline
callers and `scripts/profile_graph_readback.py`.

Evidence:

* Pre-edit required Reads and scheduler/lease/decision baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_scheduler_api.py
  tests/integration/test_graph_decisions_api.py
  tests/integration/test_graph_file_state_report_api.py
  tests/unit/test_graph_scheduler_view.py
  tests/unit/test_graph_decision_view.py` — **86 passed**.
* Post-edit required Reads and focused view suite, including the existing API
  projection tests — same command plus
  `tests/unit/test_graph_api_projection.py` — **108 passed**.
* Ruff check and format check on changed Python — **passed**; Pyright — **0
  errors, 0 warnings, 0 informations**.
* Projection-boundary, module-import, signal-routing, and `git diff --check`
  checks — **passed**.

Unresolved failures or blocked decisions: no 16b-specific issues remain.
Preserve the documented baseline failures accurately: the inherited 08h
callback `command_binding: null` failure; twelve Darwin/sandbox or
dependency-DNS environment-only failures; the pre-existing 14b command-handler
introspection failure; FR08 semantic-plan failures requiring declared
`semantic_artifact` output; the separate FR15 read-model `503
read_model_unavailable`; and planner-session fixture failures where worker
nodes omit the required `objective` field. These remain unrelated to 16b. The
full suite was not rerun for this presenter-only move.

Next slice ID and any path changes it needs: `16c — Extract bounded presenters
by view: node detail and evidence`. Do not start 16c or any later slice in this
task.

## Slice 16c handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`16c` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, and 15a–16b changes were
preserved. Slice 16d and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* Node-detail and file-state/evidence response shaping moved from the route-local
  builders in `src/orchestrator/api/routers/graph.py` to the API-owned
  `src/orchestrator/api/presenters/node_evidence.py` presenter.
* `present_graph_node_detail`, `present_graph_node_detail_from_summary`, and
  `present_graph_file_state_report` normalize event and maintained-summary
  inputs into one bounded presentation owner. Shared page metadata and cursor
  routing remain presenter-owned, while event payload rendering retains the
  established graph read budgets.

Production callers migrated; old bodies removed: the node-detail and file-state
routes call the new presenter directly. The router's historical
`build_node_detail_response`, `build_node_detail_response_from_summary`, and
`build_file_state_report_response` names remain thin compatibility delegates
for existing API/offline callers. The runtime store, SQL queries, decode paths,
byte budgets, cursor/expected-position behavior, stale or missing read-model
errors, artifact authorization, omission indicators, ordering, truncation,
and complete-versus-bounded snapshot separation were unchanged. No generic
renderer or request-time replay was introduced.

Evidence:

* Pre-edit Reads and node/evidence baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py
  tests/integration/test_graph_file_state_report_api.py
  tests/unit/test_graph_api_projection.py` — **117 passed**.
* Post-edit Reads and focused view suite — the same command plus
  `tests/unit/test_run_evidence_digest_presenter.py
  tests/integration/test_run_evidence_digest_api.py` — **135 passed**.
* Changed Python Ruff check and format check — **passed**; Pyright — **0
  errors, 0 warnings, 0 informations**.
* Projection-boundary checker, module-import checker, signal-routing checker,
  and `git diff --check` — **passed**.
* Full gate — `UV_CACHE_DIR=/tmp/task-world-uv-cache make test` — **6,502
  passed, 5 skipped, 14 failed**. The 14 are the established baseline:
  twelve Darwin/sandbox or dependency-DNS environment-only failures, the
  pre-existing 14b command-handler introspection failure, and the inherited
  08h callback `command_binding: null` failure.

Unresolved failures or blocked decisions: no 16c-specific issues remain.
Preserve the broader documented baseline accurately: the inherited 08h callback
failure; twelve environment-only failures; the pre-existing 14b introspection
failure; FR08 semantic-plan failures requiring declared `semantic_artifact`
output; the separate FR15 read-model `503 read_model_unavailable`; and
planner-session fixture failures where worker nodes omit the required
`objective` field. None is caused by 16c.

Next slice ID and any path changes it needs: `17a — Extract bounded store
readers: node-detail summaries and collections`. Do not start 17a or any later
slice in this task.

## Slice 16d handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`16d` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, and 15a–16c changes were
preserved. Slice 17a and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* Bounded health and patch-attempt response shaping moved from the route-local
  builders in `src/orchestrator/api/routers/graph.py` to the API-owned
  `src/orchestrator/api/presenters/health_patch.py` presenter.
* `present_graph_health` and `present_graph_patch_attempts` own normalized
  response construction. Their event adapters and maintained bounded-read-model
  adapters normalize into the same bounded presentation logic. Patch payload,
  diagnostic, identifier, and nested truncation helpers are presenter-owned.

Production callers migrated; old bodies removed: the graph health and patch
attempt routes retain read-model access, current-position lookup, route limits,
and HTTP response wrapping, then call the API presenter directly. The former
router-local health and patch-attempt builders were removed. Existing
`build_graph_health_response`, `build_graph_patch_attempts_response`, and
`build_expired_lease_rows` compatibility names remain available through the
router/API surfaces and delegate to the presenter implementation. No generic
renderer was introduced. Complete event replay adapters remain only for the
existing offline compatibility/test callers and normalize through the same
presenter module.

Compatibility exports retained, with callers/reason: the existing top-level
API and router helper names remain available for offline event callers and
read-contract tests; new bounded production routes use the explicit presenter
functions. The presenter preserves the existing SQL/decode/byte budgets,
cursor and current-position behavior, missing/stale read-model errors,
omission indicators, ordering, truncation metadata, patch diagnostics, and
the separation between complete replay/checkpoints and bounded API snapshots.

Evidence:

* Pre-edit required Reads baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py
  tests/integration/test_graph_file_state_report_api.py
  tests/unit/test_graph_api_projection.py` — **117 passed**.
* Pre-edit health/patch-attempt focus — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/integration/test_graph_api.py -k
  'health or patch_attempt' tests/unit/test_graph_api_projection.py -k
  'patch_attempt'` — **13 passed, 65 deselected**.
* Post-edit required Reads suite — same Reads command — **117 passed**.
* Post-edit focused health/patch-attempt view suite — same focused command —
  **13 passed, 65 deselected**.
* Changed Python Ruff check and format check — **passed**; Pyright — **0
  errors, 0 warnings, 0 informations**.
* Projection-boundary checker, module-import checker, signal-routing checker,
  and `git diff --check` — **passed**.

Unresolved failures or blocked decisions: no 16d-specific issues remain.
Preserve the broader documented baseline accurately: the inherited 08h callback
`command_binding: null` failure; twelve Darwin/sandbox or dependency-DNS
environment-only failures; the pre-existing 14b command-handler introspection
failure; FR08 semantic-plan failures requiring declared `semantic_artifact`
output; the separate FR15 read-model `503 read_model_unavailable`; and
planner-session fixture failures where worker nodes omit the required
`objective` field. None is caused by 16d. No full-suite rerun was required for
this presenter-only move; the established full-gate baseline remains the one
documented in the preceding handoffs.

Next slice ID and any path changes it needs: `17b — Extract bounded store
readers: health and evidence digest`. Do not start 17b or any later slice in
this task.

## Slice 17b handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`17b` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, 15a–16d presenter changes,
17a node-detail readers, and all unrelated worktree changes were preserved.
Slice 17c and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* Bounded graph-health queries moved from
  `src/orchestrator/graph_runtime/store.py` to
  `GraphHealthEvidenceReader.read_bounded_graph_health` in
  `src/orchestrator/graph_runtime/health_evidence_readers.py`, including
  summary freshness checks, bounded failed-node facts, patch decisions,
  verifier facts, and candidate-identity compaction.
* Evidence-digest queries moved from `GraphEventStore` to the same
  session-owned reader, including bounded node evidence, lease identity
  association, read-model fallback node selection, scheduler/deferred facts,
  lease counts, and blocker pagination limits.

Production callers continue through the existing `GraphEventStore` entry
points, which are now thin compatibility delegates that instantiate the reader
with the store's injected `AsyncSession`. The reader never receives a
`GraphEventStore`, accesses no store instance fields, repairs no read models,
and commits no transaction. Runtime exports provide
`GraphHealthEvidenceReader` and `HealthEvidenceReader` for direct bounded-read
callers. No write or transaction refactor was introduced, and no archival,
patch-attempt, file-state, or artifact-reference family was touched.

Compatibility behavior preserved: bounded SQL query shape; selected-row and
decoded-byte limits; summary freshness and fallback behavior; deterministic
ordering; node evidence truncation/omission indicators; scheduler and lease
counts; candidate identity hashing; and the existing session/transaction
ownership.

Evidence:

* Pre-edit required Reads baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py
  tests/integration/test_graph_file_state_report_api.py
  tests/unit/test_graph_api_projection.py` — **117 passed**.
* Pre-edit named contract-matrix baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_read_contract_matrix.py` — **8 passed**.
* Post-edit required Reads suite — same Reads command — **117 passed**.
* Post-edit named contract-matrix test — same named command — **8 passed**.
* Evidence-digest integration coverage —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_run_evidence_digest_api.py` — **11 passed**.
* Changed Python Ruff check and format check — **passed**; Pyright — **0
  errors, 0 warnings, 0 informations**.
* Projection-boundary checker, module-import checker, signal-routing checker,
  and `git diff --check` — **passed**.

Unresolved failures or blocked decisions: no 17b-specific issues remain. The
known broader baseline remains unchanged: inherited 08h callback
`command_binding: null` failure; twelve Darwin/sandbox or dependency-DNS
environment-only failures; the pre-existing 14b command-handler introspection
failure; FR08 semantic-plan failures requiring declared `semantic_artifact`
output; the separate FR15 read-model `503 read_model_unavailable`; and
planner-session fixture failures where worker nodes omit the required
`objective` field. None is caused by 17b. No full-suite rerun was required for
this bounded-reader extraction.

Next slice ID and any path changes it needs: `17c — Extract bounded store
readers: archival and patch-attempt pages`. Do not start 17c or any later slice
in this task.

## Slice 17a handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`17a` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, 15a–16d presenter changes,
and all unrelated worktree changes were preserved. Slice 17b and all later
slices were untouched.

Old owner -> new owner (symbols and paths):

* Bounded node-detail summary and collection reads moved from
  `src/orchestrator/graph_runtime/store.py` to the session-owned
  `GraphNodeDetailReader` in
  `src/orchestrator/graph_runtime/node_detail_readers.py`.
* `GraphNodeDetailReader.read_current_summary` owns current-position,
  checkpoint freshness, missing-owner-row, and unknown-node behavior.
  `read_collection_prefix` owns the typed bounded collection result, exact
  totals, selected-row ordering, active-lease selection, and payload-byte
  checks.

Production callers migrated; old bodies removed: the store's
`read_current_node_detail_summary` entry point delegates to the injected-
session reader, and `read_node_detail_summary` retains only its explicit
maintenance fallback before delegating the row read. The store's collection
helper is a thin compatibility adapter used by existing summary-maintenance
writers. Readers receive only `AsyncSession`; they do not receive
`GraphEventStore`, access store instance fields, mutate read models, or commit
transactions. No write or transaction refactor was introduced.

Compatibility exports retained, with callers/reason: `GraphNodeDetailReader`,
`NodeDetailReader`, and the typed `NodeDetailCollectionPrefix` result are
exported through `orchestrator.graph_runtime`; existing `GraphEventStore`
read methods remain available for API, runtime, and offline callers. Existing
bounded SQL shape, selected-row and decoded-byte limits, fallback behavior,
pagination/collection metadata, stale-position handling, omission indicators,
and transaction/read ownership remain unchanged.

Evidence:

* Pre-edit required Reads and node-detail baseline —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py
  tests/integration/test_graph_file_state_report_api.py
  tests/unit/test_graph_api_projection.py` — **117 passed**.
* Post-edit required Reads suite — same command — **117 passed**.
* Post-edit named node-detail integration test —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_node_detail_read_models.py` — **14 passed**.
* Changed Python Ruff check and format check — **passed**; Pyright — **0
  errors, 0 warnings, 0 informations**.
* Projection-boundary checker, module-import checker, signal-routing checker,
  and `git diff --check` — **passed**.

Unresolved failures or blocked decisions: no 17a-specific issues remain. The
known broader baseline remains: inherited 08h callback `command_binding: null`
failure; twelve Darwin/sandbox or dependency-DNS environment-only failures;
the pre-existing 14b command-handler introspection failure; FR08 semantic-plan
failures requiring declared `semantic_artifact` output; the separate FR15
read-model `503 read_model_unavailable`; and planner-session fixture failures
where worker nodes omit the required `objective` field. No full-suite rerun was
required for this bounded-reader extraction; these baseline failures remain
unrelated to 17a.

Next slice ID and any path changes it needs: `17b — Extract bounded store
readers: health and evidence digest`. Do not start 17b or any later slice in
this task.

## Slice 17c handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`17c` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, 15a–16d presenter changes,
17a–17b readers, and all unrelated worktree changes were preserved. Slice 17d
and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* Bounded archival topology, final-blocker, and region page queries moved from
  `src/orchestrator/graph_runtime/store.py` to
  `GraphArchivalReader.read_current_archival_view_page` in
  `src/orchestrator/graph_runtime/archival_readers.py`. The reader owns current
  position checks, expected-position mismatch handling, archival checkpoint
  freshness, keyset pagination, selected-row byte checks, page byte budgets,
  omission/truncation metadata, and typed `BoundedGraphPage` results.
* Bounded patch-attempt identity and fact queries moved from
  `GraphEventStore.read_graph_patch_attempt_page`, including
  `_read_legacy_patch_creation_fallback`, to
  `GraphArchivalReader.read_graph_patch_attempt_page`. The reader preserves
  identity pagination, selected fact caps, decoded-byte limits, legacy
  contiguous-creation fallback, deduplication, orphan/capped/partial
  indicators, and typed `GraphPatchAttemptPage` results.

Production callers continue through the existing `GraphEventStore` entry
points, which are now thin compatibility delegates that instantiate
`GraphArchivalReader` with the store's injected `AsyncSession`. The reader
receives only the session, accesses no `GraphEventStore` fields, repairs no
read models, and commits no transaction. Runtime exports provide
`GraphArchivalReader` and `ArchivalReader` for direct bounded-read callers.
No write or transaction refactor was introduced, and no file-state or
authorized-artifact family was touched.

Compatibility behavior preserved: bounded SQL query shape; selected-row and
decoded-byte limits; legacy fallback behavior; identity and keyset pagination;
expected-position and stale-checkpoint handling; deterministic ordering;
truncation, orphan, capped, and partial omission indicators; and existing
session/transaction ownership.

Evidence:

* Pre-edit required Reads baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py
  tests/integration/test_graph_file_state_report_api.py
  tests/unit/test_graph_api_projection.py` — **117 passed**.
* Pre-edit named archival-query baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/unit/test_graph_archival_queries.py` —
  **2 passed**.
* Post-edit required Reads suite — same Reads command — **117 passed**.
* Post-edit named archival-query test — same named command — **2 passed**.
* Post-edit focused archival/patch-attempt API projection coverage — **4 passed,
  20 deselected**.
* Changed Python Ruff check and format check — **passed**; Pyright — **0
  errors, 0 warnings, 0 informations**.
* Projection-boundary checker, module-import checker, signal-routing checker,
  and `git diff --check` — **passed**.

Unresolved failures or blocked decisions: no 17c-specific issues remain. No
full-suite rerun was required for this bounded-reader extraction. Preserve the
broader documented baseline accurately: the inherited 08h callback
`command_binding: null` failure; twelve Darwin/sandbox or dependency-DNS
environment-only failures; the pre-existing 14b command-handler
introspection failure; FR08 semantic-plan failures requiring declared
`semantic_artifact` output; the separate FR15 read-model `503
read_model_unavailable`; and planner-session fixture failures where worker
nodes omit the required `objective` field. None is caused by 17c.

Next slice ID and any path changes it needs: `17d — Extract bounded store
readers: file-state and authorized artifact references`. Do not start 17d or
any later slice in this task.

## Slice 17d handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`17d` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, presenter changes, and
17a–17c readers were preserved. Slice 18a and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* The bounded file-state boundary page and its oversized-boundary path fallback,
  gatekeeper-fact association, selected-row/decoded-byte checks, pagination,
  omission indicators, and orphan counting moved from
  `src/orchestrator/graph_runtime/store.py` to
  `GraphFileStateReader.read_file_state_report_page` and its session-owned
  helpers in `src/orchestrator/graph_runtime/file_state_readers.py`.
* Run-scoped artifact authorization and the project-scoped artifact-retention
  probe moved from `GraphEventStore` to
  `GraphArtifactReferenceReader`. The reader returns the typed
  `AuthorizedArtifactReference`; the store compatibility method retains its
  historical dictionary result for API and offline callers.

Production callers remain compatible through thin `GraphEventStore` delegates
that instantiate readers with the store's injected `AsyncSession`. Readers
receive no `GraphEventStore`, access no store fields, repair no read models,
and commit no transaction. The durable `append_artifact_references` writer and
all other write/transaction coordination remain in `GraphEventStore`; no second
event-repository wrapper was introduced.

Compatibility behavior preserved: bounded SQL event selection with `limit + 1`,
selected-row and decoded-byte limits, SQL-only compaction before Python decode,
oversized file-state path fallback, cache-path filtering and classification
counts, gatekeeper fact caps and record-ID association, pagination, orphan and
malformed/oversized omission errors, deterministic ordering, and missing or
foreign/unreferenced artifact denial. Artifact serving continues to require the
durable `(run_id, content_hash)` authorization fact and never falls back to
scanning event JSON.

Compatibility exports retained, with callers/reason: `GraphFileStateReader`,
`FileStateReader`, `GraphArtifactReferenceReader`,
`ArtifactReferenceReader`, and `AuthorizedArtifactReference` are exported from
`orchestrator.graph_runtime`; existing `GraphEventStore` entry points remain
available to API, GC, recovery, and offline callers.

Evidence:

* Pre-edit required Reads baseline was recorded by the preceding 17c handoff —
  **117 passed**. The 17d named pre-edit baseline —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_file_state_report_api.py` — **10 passed**.
* Post-edit required Reads suite —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py
  tests/integration/test_graph_file_state_report_api.py
  tests/unit/test_graph_api_projection.py` — **117 passed**.
* Post-edit named file-state integration test — same named command — **10
  passed**.
* Artifact authorization acceptance —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_artifact_api.py` — **13 passed**, including
  unauthenticated, foreign-run, unreferenced, durable-index, and retention
  behavior.
* Supplemental file-state durability and recovery authorization coverage —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_outbox_durability.py
  tests/integration/test_recovery_rejection_evidence.py` — **19 passed**.
* Changed Python Ruff check and format check — **passed**; Pyright — **0
  errors, 0 warnings, 0 informations**.
* Projection-boundary checker, module-import checker, signal-routing checker,
  and `git diff --check` — **passed**.

Unresolved failures or blocked decisions: no 17d-specific issues remain. The
known broader baseline remains unchanged: the inherited 08h callback
`command_binding: null` failure; twelve Darwin/sandbox or dependency-DNS
environment-only failures; the pre-existing 14b command-handler introspection
failure; FR08 semantic-plan failures requiring declared `semantic_artifact`
output; the separate FR15 read-model `503 read_model_unavailable`; and
planner-session fixture failures where worker nodes omit the required
`objective` field. None is caused by 17d. No full-suite rerun was required for
this bounded-reader extraction.

Next slice ID and any path changes it needs: `18a — Extract maintained
read-model writers: event summaries and artifact-reference maintenance`. Do not
start 18a or any later slice in this task.

## Slice 18a handoff

Status and source revision/worktree: complete; the current worktree is based on
source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with slices
`01`–`18a` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool extractions, presenter changes, and
17a–17d readers were preserved. Slice 18b and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* Transaction-scoped event-summary and artifact-reference maintenance moved
  from `GraphEventStore` in
  `src/orchestrator/graph_runtime/store.py` to
  `GraphMaintainedReadModelWriter` in
  `src/orchestrator/graph_runtime/maintained_writers.py`.
* The writer owns `append_event_summaries`, validated artifact-reference
  extraction, duplicate/conflict handling, and the corresponding staged ORM
  rows. `GraphEventStore.append_event_summaries` and
  `GraphEventStore.append_artifact_references` remain thin compatibility
  delegates.

Production callers migrated; old writer bodies removed: `append_events` still
owns relationship validation, event-row staging, JSONL outbox staging, and the
existing writer order: event summaries, artifact references, node-detail
maintenance, projection snapshot maintenance, and usage maintenance. The
writer receives the caller's existing `AsyncSession` and typed event data; it
never opens a session or commits. Rebuild callers retain their own transaction
ownership. The store accepts a narrow injected writer port so failure tests use
a real delegating failure collaborator rather than mocks.

Compatibility behavior preserved: compact event-summary payload selection and
all truncation/hash metadata; exact run-scoped artifact authorization facts;
duplicate-reference idempotency; conflicting-reference rejection; direct
maintenance entry points; append/rebuild ordering; and the existing reader and
presenter contracts. No tables, schema versions, outbox protocol, or writer
commit boundaries changed.

Rollback evidence: a real injected writer decorator stages summaries and
artifact references, then raises before the caller commits. A fresh session
observes zero `events_v2` rows, zero event-summary rows, zero artifact-reference
rows, and no JSONL outbox journal. A separate test proves the default writer
stages both maintained families inside the caller-owned transaction.

Evidence:

* Pre-edit required Reads baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py` — **85 passed**.
* Pre-edit write/rollback baseline — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q tests/integration/test_graph_event_store.py
  tests/integration/test_graph_outbox_crash_points.py
  tests/integration/test_graph_outbox_durability.py
  tests/integration/test_graph_read_models.py -k 'append or rollback or atomic
  or outbox or summary or artifact or rebuild'` — **48 passed, 28 deselected**.
* Post-edit required Reads suite — same Reads command — **85 passed**.
* Post-edit write/rollback-focused group including the new writer coverage —
  **50 passed, 28 deselected**.
* Full relevant event-store coverage —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_event_store.py` — **34 passed**.
* Full existing outbox crash-point matrix —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_outbox_crash_points.py` — **24 passed**.
* Artifact authorization/API coverage —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_artifact_api.py` — **13 passed**.
* New maintained-writer integration coverage — **2 passed**.
* Additional artifact/controller/replay selection — **21 passed, 40 deselected**.
* Changed Python Ruff check and format check — **passed**; Pyright — **0
  errors, 0 warnings, 0 informations**.
* Projection-boundary checker, module-import checker, signal-routing checker,
  and `git diff --check` — **passed**.

Unresolved failures or blocked decisions: no 18a-specific issues remain. The
known broader baseline remains unchanged: the inherited 08h callback
`command_binding: null` failure; twelve Darwin/sandbox or dependency-DNS
environment-only failures; the pre-existing 14b command-handler
introspection failure; FR08 semantic-plan failures requiring declared
`semantic_artifact` output; the separate FR15 read-model `503
read_model_unavailable`; and planner-session fixture failures where worker
nodes omit the required `objective` field. None is caused by 18a. No full
application suite rerun was required for this bounded writer extraction.

Next slice ID and any path changes it needs: `18b — Extract maintained
read-model writers: node-detail maintenance`. Do not start 18b or any later
slice in this task.

## Slice 18b handoff

Status and source revision/worktree: complete; the current worktree remains
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`18b` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool, presenter, and reader work was preserved.
Slice 18c and all later slices were untouched.

Old owner -> new owner (symbols and paths):

* The transaction-facing node-detail append entry point moved from direct
  `GraphEventStore.append_node_detail_summaries` maintenance to
  `GraphMaintainedReadModelWriter.append_node_detail_summaries` in
  `src/orchestrator/graph_runtime/maintained_writers.py`.
* `GraphEventStore.append_node_detail_summaries` is now a thin compatibility
  delegate. The established bounded normalized-fact algorithm remains one
  store-internal implementation, invoked through the injected writer against
  the caller's existing `AsyncSession`; no duplicate node-detail reducer or
  independent transaction boundary was introduced.

Production callers migrated; coordinator and ordering retained:
`GraphEventStore.append_events` still performs relationship validation,
event-row staging, JSONL-outbox staging, then invokes maintained writers in the
unchanged order: event summaries, artifact references, node-detail summaries,
projection snapshot maintenance, and usage maintenance. The node-detail writer
receives typed events, expected position, and the validated projection, does not
commit, and retains bounded append/rebuild equivalence through the same
normalized fact and prefix path. No table, schema, outbox, or writer commit
contract changed.

Rollback evidence: a real injected node-detail writer decorator stages event
summaries, artifact references, node-detail summary/fact/checkpoint rows, then
raises before commit. A fresh session observes zero `events_v2`, summary,
artifact-reference, node-detail summary, node-detail fact, and node-detail
checkpoint rows; no JSONL journal is published. This complements the existing
18a failure-after-artifact-reference proof.

Evidence:

* Required Reads group — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest
  --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py` — **85 passed**.
* Full named node-detail integration coverage — included in the focused
  event-store/node-detail run — **75 passed**.
* Writes and rollback group — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run
  pytest --run-slow -n 0 -q tests/integration/test_graph_event_store.py
  tests/integration/test_graph_outbox_crash_points.py
  tests/integration/test_graph_outbox_durability.py
  tests/integration/test_graph_read_models.py -k 'append or rollback or atomic
  or outbox or summary or artifact or rebuild or node_detail'` — **48 passed,
  28 deselected**.
* Full relevant event-store/outbox/crash writer set — `tests/integration/
  test_graph_event_store.py`, `test_graph_outbox_crash_points.py`,
  `test_graph_outbox_durability.py`, and `test_graph_maintained_writers.py` —
  **72 passed**; controller and crash-barrier/bounded-maintenance coverage —
  **10 passed**.
* Changed-file Ruff and format checks passed; Pyright — **0 errors, 0 warnings,
  0 informations**. Projection-boundary, module-import, signal-routing, and
  `git diff --check` all passed.

Unresolved failures or blocked decisions: no 18b-specific issue remains. The
known broader baseline is unchanged: inherited 08h callback
`command_binding: null`; twelve Darwin/sandbox or dependency-DNS environment
failures; pre-existing 14b command-handler introspection; FR08 semantic-plan
failures requiring declared `semantic_artifact` output; separate FR15
`503 read_model_unavailable`; and planner-session fixture failures where worker
nodes omit required `objective`. No full application-suite rerun was required.

Next slice ID and any path changes it needs: `18c — Extract maintained
read-model writers: checkpoint and bounded-snapshot maintenance`. Do not start
18c or any later slice in this task.

## Slice 18c handoff

Status and source revision/worktree: complete; the current worktree remains
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`18c` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool, presenter, reader, and 18a/18b writer
work was preserved. Slice 18d and every later slice were untouched.

Old owner -> new owner (symbols and paths):

* The transaction-facing runtime checkpoint and bounded projection-snapshot
  entry point moved from direct `GraphEventStore.advance_projection_snapshot`
  maintenance to `GraphMaintainedReadModelWriter.advance_projection_snapshot`
  in `src/orchestrator/graph_runtime/maintained_writers.py`.
* `GraphEventStore.advance_projection_snapshot` is now a thin compatibility
  delegate. Its established, bounded in-transaction algorithm remains one
  store-internal implementation, invoked through the injected writer with the
  caller's existing `AsyncSession`; no duplicate reducer, independent session,
  or writer-owned commit was introduced.

Production callers migrated; coordinator and ordering retained:
`GraphEventStore.append_events` still validates relationships, stages event
rows and JSONL outbox rows, then invokes writers in the unchanged order: event
summaries, artifact references, node-detail summaries, projection snapshot
maintenance, and usage maintenance. The checkpoint writer receives typed
events, expected position, and validated current/previous projections. It
preserves full checkpoint state separately from the bounded public snapshot;
append/rebuild use the same retained projection shape. No table, schema,
outbox, or commit contract changed.

Rollback evidence: a real injected projection-snapshot writer decorator stages
all preceding families plus projection checkpoint and bounded-snapshot rows,
then raises before commit. A fresh session observes zero event, summary,
artifact-reference, node-detail summary/fact/checkpoint, projection checkpoint,
and projection snapshot rows; no JSONL journal is published. This extends the
existing 18a and 18b failure-after-derived-write coverage without mocks.

Evidence:

* Required Reads group — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest
  --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py` — **85 passed**.
* Required Writes group plus maintained-writer rollback coverage —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_event_store.py
  tests/integration/test_graph_controller_transactions.py
  tests/integration/test_graph_outbox_durability.py
  tests/integration/test_graph_outbox_crash_points.py
  tests/integration/test_graph_runtime_durable_projections.py
  tests/integration/test_graph_maintained_writers.py` — **79 passed**.
* Projection/replay closure, including checkpoint integrity, bounded rebuild,
  immutability, and boundary coverage — **809 passed**.
* Changed-file Ruff and format checks passed; Pyright — **0 errors, 0 warnings,
  0 informations**. Projection-boundary, module-import, signal-routing, and
  `git diff --check` all passed.

Unresolved failures or blocked decisions: no 18c-specific issue remains. The
known broader baseline is unchanged: inherited 08h callback `command_binding:
null`; twelve Darwin/sandbox or dependency-DNS environment failures;
pre-existing 14b command-handler introspection; FR08 semantic-plan failures
requiring declared `semantic_artifact` output; separate FR15 `503
read_model_unavailable`; and planner-session fixture failures where worker
nodes omit required `objective`. No full application-suite rerun was required.

Next slice ID and any path changes it needs: `18d — Extract maintained
read-model writers: usage and archival maintenance`. Do not start 18d or any
later slice in this task.

## Slice 18d handoff

Status and source revision/worktree: complete; the current worktree remains
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`18d` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool, presenter, reader, and 18a–18c writer
work was preserved. Slice 19 and every later slice were untouched.

Old owner -> new owner (symbols and paths):

* Usage append/reset entry points moved from direct `GraphEventStore` ownership
  to `GraphMaintainedReadModelWriter.append_run_usage_events` and
  `reset_run_usage_read_model` in
  `src/orchestrator/graph_runtime/maintained_writers.py`.
* Archival generation entry points moved from direct
  `GraphEventStore.rebuild_archival_views` ownership to
  `GraphMaintainedReadModelWriter.rebuild_archival_views` in the same writer
  layer. The established bounded in-transaction algorithms remain the sole
  concrete implementations in `store.py`, injected into the scoped writer;
  no duplicate repository, second session, or writer-owned commit was added.

Production callers migrated; coordinator and ordering retained:
`GraphEventStore.append_events` still validates relationships, stages event
and JSONL outbox rows, then calls writers in the existing order: event
summaries, artifact references, node-detail summaries, projection snapshot,
and usage. Rebuild callers still own their transaction and route archival
generation through the same scoped writer. Usage keeps its durable
`graph_usage_key` idempotency check, so retries cannot double-count a model
fact. Tables, schema versions, and outbox protocol are unchanged.

Rollback evidence: `FailAfterUsageWriter` is a real injected writer decorator
that delegates all preceding maintained writes, stages graph usage on a real
`RunModel`, then raises before commit. A fresh session sees no event, outbox,
summary, artifact-reference, node-detail, projection checkpoint/snapshot, or
usage read-model changes; no JSONL journal is published. Existing archival
replacement/crash-point coverage continues to pass through the writer entry
point.

Files changed for 18d:

* `src/orchestrator/graph_runtime/maintained_writers.py`
* `src/orchestrator/graph_runtime/store.py`
* `tests/integration/test_graph_maintained_writers.py`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Focused maintained-writer and required usage persistence coverage —
  `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_maintained_writers.py
  tests/integration/test_graph_usage_persistence.py` — **12 passed**.
* Required Reads group — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest
  --run-slow -n 0 -q tests/integration/test_graph_api.py
  tests/integration/test_graph_read_contract_matrix.py
  tests/integration/test_graph_read_models.py
  tests/integration/test_graph_node_detail_read_models.py` — **85 passed**.
* Required Writes group, including event-store/controller/outbox/crash-point
  coverage and usage persistence — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv
  run pytest --run-slow -n 0 -q tests/integration/test_graph_event_store.py
  tests/integration/test_graph_controller_transactions.py
  tests/integration/test_graph_outbox_durability.py
  tests/integration/test_graph_outbox_crash_points.py
  tests/integration/test_graph_runtime_durable_projections.py
  tests/integration/test_graph_maintained_writers.py
  tests/integration/test_graph_usage_persistence.py` — **87 passed**.
* Changed-file Ruff and format checks passed; Pyright — **0 errors, 0
  warnings, 0 informations**. Projection-boundary, module-import,
  signal-routing, and `git diff --check` all passed.

Unresolved failures or blocked decisions: no 18d-specific issue remains. The
known broader baseline is unchanged: inherited 08h callback `command_binding:
null`; twelve Darwin/sandbox or dependency-DNS environment failures;
pre-existing 14b command-handler introspection; FR08 semantic-plan failures
requiring declared `semantic_artifact` output; separate FR15 `503
read_model_unavailable`; and planner-session fixture failures where worker
nodes omit required `objective`. An additional unrelated existing FR09
acceptance assertion expects an older gap-planner tool list, while the current
catalog includes `create_corrective_region`; it fails before archival
maintenance is invoked. No full application-suite rerun was required.

Next slice ID and any path changes it needs: `19 — Extract process ownership`.
Do not start slice 19 or any later slice in this task.

## Slice 19 handoff

Status and source revision/worktree: complete; the current worktree remains
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`19` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool, presenter, reader, writer, and runtime
work was preserved. Slice 20 and every later slice were untouched.

Old owner -> new owner (symbols and paths):

* `RunnerOwnedProcessRegistry`, its local cancellation state, exact
  PID/create-time/command identity helpers, and the narrow process-owner
  protocols moved from `src/orchestrator/graph_runtime/dispatch.py` to the
  focused `src/orchestrator/graph_runtime/process_ownership.py` owner.
* `GraphDispatchExecutor` still accepts the existing injected
  `GraphProcessRegistry` interface. It recognizes the injected
  `RunnerProcessOwner` protocol only for newly spawned local executions;
  recovery-only injected registries retain their existing reattach behavior.
  The public `orchestrator.graph_runtime` exports for
  `RunnerOwnedProcessRegistry` and `GraphProcessRegistry` remain unchanged.

Ownership and cleanup invariants retained: the process-owner module contains
only process-local task reservations, exact child identity observation, and
quiescence. API lifecycle composition continues to inject the one registry into
the graph runner and signal consumer; no registry state is persisted or passed
through API lifecycle state. Dispatch still owns session/submission closures,
its worktree lock, and durable reconciliation. Quiescence still invokes the
exact runner cancellation boundary, cancels the task, drains it without a
timeout, and only then releases the local owner, preserving the established
cleanup order and preventing recovery from racing a mutating runner.

Files changed for 19:

* `src/orchestrator/graph_runtime/process_ownership.py`
* `src/orchestrator/graph_runtime/dispatch.py`
* `src/orchestrator/graph_runtime/__init__.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Required liveness reconciliation coverage — `UV_CACHE_DIR=/tmp/task-world-uv-cache
  uv run pytest --run-slow -n 0 -q
  tests/integration/test_graph_liveness_reconciliation.py` — **19 passed**.
  It exercises active-run cancellation, exact-owner replacement and repeated
  cancellation, observed child identity loss, and missing process recovery
  after restart with real subprocesses and injected collaborators.
* Public-export plus liveness rerun — `tests/unit/test_graph_public_exports.py`
  and `tests/integration/test_graph_liveness_reconciliation.py` — **27 passed**.
* Runtime E2E portion — `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest
  --run-e2e -n 0 -q tests/integration/test_graph_runner_e2e.py` — **27 passed**.
* Remaining Runtime group — `tests/unit/test_graph_dispatch_on_output.py`,
  `tests/integration/test_graph_runner_recovery_dispatch.py`,
  `tests/integration/test_graph_submission_quality_gate.py`, and
  `tests/integration/test_graph_outbox_crash_points.py` — **157 passed, 1
  failed**. The single failure is the pre-existing sandbox restriction: Git
  cannot create the disposable linked worktree under `.git/worktrees`
  (`Operation not permitted`) for the hermetic submission-gate test; it occurs
  before the slice-19 process owner is involved.
* Changed-file Ruff and format checks passed; Pyright — **0 errors, 0
  warnings, 0 informations**. Projection-boundary, module-import,
  signal-routing, and `git diff --check` all passed.

Unresolved failures or blocked decisions: no 19-specific issue remains. The
known broader baseline is unchanged: inherited 08h callback `command_binding:
null`; Darwin/sandbox or dependency-DNS environment-only failures (including
the linked-worktree permission failure above); pre-existing 14b command-handler
introspection; FR08 semantic-plan failures requiring declared
`semantic_artifact` output; separate FR15 `503 read_model_unavailable`; planner
session fixture failures where worker nodes omit required `objective`; and the
unrelated FR09 assertion expecting an older gap-planner tool list. No full
application-suite rerun was required.

Next slice ID and any path changes it needs: `20 — Extract check workspace
execution`. Do not start slice 20 or any later slice in this task.

## Slice 20 handoff

Status and source revision/worktree: complete; the current worktree remains
based on source revision `e433cfb406d2e34649fe3314b24318850efa7e84`, with
slices `01`–`20` and the review/progress changes uncommitted. Existing UI,
documentation, command/decision/tool, presenter, reader, writer, and runtime
work was preserved. Slice 21 and every later slice were untouched.

Old owner -> new owner (symbols and paths):

* Disposable check workspace preparation, dependency provisioning, command
  process management, timeout/result classification, output externalization,
  and cleanup moved from `src/orchestrator/graph_runtime/dispatch.py` to
  `src/orchestrator/graph_runtime/check_execution.py`.
* `GraphDispatchExecutor` retains graph command binding, record construction,
  acknowledgement, submission, and its existing worktree-boundary interface.
  The new owner receives a typed `CheckWorkspaceExecutionRequest` and returns
  bounded execution evidence; it does not receive a dispatcher or session.

Production callers migrated; old bodies/aliases removed: dispatch now delegates
the physical check execution to `execute_check_workspace` while preserving the
private `_execute_check_command` compatibility seam used by existing runtime
tests. The moved worktree, package policy, process, classification, and output
helpers no longer remain in dispatch. Public graph-runtime exports retain the
two established output-limit constants and add the typed check-execution owner
surface.

Ownership and policy invariants retained: bound file-state checks use their
exact disposable snapshot checkout; unbound checks use the already-isolated run
worktree, never the main checkout. The unchanged dependency policy first uses
the snapshot's modules, then symlinks source `node_modules`, then runs the same
`npm ci --prefer-offline --no-audit --no-fund` fallback. Timeout remains
`timeout` with no exit code; failure classification and the 16,384-byte
externalization/4,000-character tail limits are unchanged. Cancellation now
kills and drains the exact process group before cancellation-safe workspace
cleanup, so a check cannot keep a disposable checkout alive after dispatch has
released ownership.

Files changed for 20:

* `src/orchestrator/graph_runtime/check_execution.py`
* `src/orchestrator/graph_runtime/dispatch.py`
* `src/orchestrator/graph_runtime/__init__.py`
* `tests/unit/test_graph_dispatch_on_output.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Focused execution plus required nested gate regression — `tests/unit/test_graph_dispatch_on_output.py` and `tests/integration/test_graph_submission_gate_nested_regressions.py` — **110 passed**. The new real-process regression cancels a sleeping snapshot check and verifies its temporary `git worktree` registration is gone; existing tests cover exact snapshot identity, source-module symlink provisioning, success/failure/tool-unavailable classification, and record contracts.
* The focused output-artifact selection has **115 passed, 1 known baseline failure**. `test_exact_byte_threshold_stays_inline_without_artifact` reaches the pre-existing 32,768-byte graph event envelope limit when the exact 16,384-byte inline output is duplicated in the normalized accepted-record payload; it fails before any slice-20-specific path. Larger output externalization and tails pass.
* Runtime selection — unit dispatch, runner recovery, submission quality gate, and outbox crash points — reached **130 passed, 1 known baseline failure** before stopping at the existing sandbox restriction: Git cannot create the disposable linked worktree under `.git/worktrees` (`Operation not permitted`) for `test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout`. This is the same environment limitation recorded by slice 19, before check-execution code is reached.
* Runtime E2E portion — `tests/integration/test_graph_runner_e2e.py` with `--run-e2e` — **27 passed** in 50.34 seconds.
* Joined deterministic lifecycle — `uv run python examples/recovery/deterministic_lifecycle.py` — passed with graph/workflow `completed`, both checks `passed`, no active leases, owned processes, or pending outbox work.
* Joined qualification — `tests/integration/test_reliable_plan_product_path_qualification.py` — **10 passed** in 431.17 seconds.
* Changed-file Ruff and format checks passed; Pyright — **0 errors, 0 warnings, 0 informations**. Projection-boundary, module-import, signal-routing, and `git diff --check` passed.

Unresolved failures or blocked decisions: no 20-specific issue remains. The
known broader baseline is unchanged: inherited 08h callback `command_binding:`
`null`; Darwin/sandbox or dependency-DNS environment-only failures (including
the linked-worktree permission failure above); pre-existing 14b command-handler
introspection; FR08 semantic-plan failures requiring declared
`semantic_artifact` output; separate FR15 `503 read_model_unavailable`; planner
session fixture failures where worker nodes omit required `objective`; the
unrelated FR09 assertion expecting an older gap-planner tool list; and the
existing exact-inline check-output graph-envelope limit described above. No full
application-suite rerun was required.

Next slice ID and any path changes it needs: `21 — Introduce per-execution
state`. It may use the typed check-execution owner but must not alter its
dispatch/submission boundary. Do not start slice 21 or any later slice in this
task.

## Slice 21 handoff

Status: complete; the uncommitted worktree remains based on
`e433cfb406d2e34649fe3314b24318850efa7e84`. Slices `01`–`21` are present;
slice 22 and all later slices were untouched.

Old owner -> new owner: `_run_agent`'s execution-local mutable facts and
runner-facing callbacks now belong to private typed
`_AgentExecutionSession` in `src/orchestrator/graph_runtime/dispatch.py`. The
executor constructs one session per invocation and injects the clarification,
output, graph-patch, rejection-limit, and existing submission collaborators.
It retains task/process ownership, runner invocation, submission/finalization,
recovery, and phase ordering. The session is never retained or used as a
dispatcher, and the existing booleans remain booleans.

Execution-local closure inventory:

| Item | Initial | Writer | Reader | Lifetime/cancellation |
|---|---|---|---|---|
| grades | empty typed list | grade callback | general submit | one session; closed callbacks reject |
| patch flags (submitted, accepted, successor, finalization) | `False` | patch callback | submit/result/recovery | one session; patch rejects after close |
| submit/final flags and acknowledgement | `False` / `None` | submit callback | duplicate submit/witness/recovery | one session; managed durable reconnect readback remains valid |
| rejection details/categories/budget flag | `None` / empty set / `False` | submit rejection paths | recovery/cancellation | no counter/category crosses sessions |
| planner rejection flag and current task | `False` / current task | rejected patch | result/cancellation recovery | cancels only its owning task |
| clarification event | new event | clarification callback | runner wrapper | one session; existing drain behavior unchanged |
| MCP token, registry, request index | `None`, injected, `0` | MCP setup/factory | URL/factory/close | exact registration unmounted on normal, exception, and cancellation exits |
| checklist, submit, patch, grade, output, clarification, MCP callbacks | bound session methods | construction/injected collaborators | runner/MCP | direct/tool callbacks reject after close; managed duplicate submit re-reads canonical acknowledgement |

Production callers migrated; old mutable closure state removed: runner and MCP
surfaces receive bound session methods. Decision receipt/rejection accounting,
submission decoding, quality gates, witnessing, finalization, and recovery stay
in their existing dispatch implementations for slices 22–24. The session's
idempotent `close()` unmounts only its own MCP token.

Files changed for 21:

* `src/orchestrator/graph_runtime/dispatch.py`
* `tests/unit/test_graph_dispatch_on_output.py`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* New focused cases prove separate executions isolate patch flags, MCP
  registrations/tokens, acknowledgements, and rejection state; and prove late
  direct/tool callback rejection with MCP cleanup after normal completion,
  runner exception, and cancellation.
* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q
  tests/unit/test_graph_dispatch_on_output.py` — **113 passed**.
* Runtime group: unit dispatch **113 passed**;
  `test_graph_runner_recovery_dispatch.py` **17 passed**;
  `test_graph_submission_quality_gate.py` **9 passed**;
  `test_graph_outbox_crash_points.py` **24 passed** — **163 passed** total.
* Required runtime E2E group — all **27 passed**, split into bounded foreground
  commands. The durable managed duplicate-submit reconnect test passed.
* Changed-file Ruff/format and Pyright passed (**0 errors, 0 warnings, 0
  informations**); graph-projection boundary, module-import, signal-routing,
  and `git diff --check` passed.

Known baseline failures remain unchanged: inherited 08h `command_binding:
null`; Darwin/sandbox or dependency-DNS environment failures; pre-existing 14b
command-handler introspection; FR08 declared-`semantic_artifact` failures; FR15
`503 read_model_unavailable`; planner fixtures without worker `objective`; the
FR09 older tool-list assertion; and the exact-inline check-output envelope
limit. No full-suite claim is made.

Next: `22 — Extract decision submission orchestration`. Use the session's
injected `submit_handler` seam; leave general/advisory submission to slice 23
and completion/recovery coordination to slice 24.

## Slice 22 handoff

Status: complete. Slice 22 only was implemented on top of the completed slice
21 work. Slices `23+` were untouched.

Old owner -> new owner: decision-v1 submission decoding, authority validation,
dry-run consequence checks, boundary staging, and durable rejection
accounting/receipts now belong to `DecisionSubmissionOrchestrator` in
`src/orchestrator/graph_runtime/decision_submission.py`. Dispatch retains the
session and runner lifecycle, while passing a narrow typed runtime adapter for
controller reads, worktree boundaries, artifacts, gates, staging, and
acknowledgement reads. Advisory and legacy submission paths remain in dispatch.
Staged submissions remain non-terminal and cannot become accepted completion
until the existing witness/finalization path succeeds.

Files changed for 22:

* `src/orchestrator/graph_runtime/decision_submission.py`
* `src/orchestrator/graph_runtime/dispatch.py`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Runtime and Decisions focus — `tests/unit/test_graph_dispatch_on_output.py`,
  `tests/unit/test_graph_decisions.py`, and
  `tests/integration/test_decision_recovery_crash_matrix.py` — **242 passed**.
  This includes missing/invalid answers, stale contract/lease/snapshot,
  duplicate delivery, persisted rejection budget, runner failure after
  staging, and acknowledgement ordering.
* Changed-file Ruff passed; Pyright passed with **0 errors, 0 warnings, 0
  informations**. Graph-projection boundary, signal-routing, and
  `git diff --check` passed.

Known baseline failures remain unchanged: inherited 08h `command_binding:`
`null`; Darwin/sandbox or dependency-DNS environment failures; pre-existing
14b command-handler introspection; FR08 declared-`semantic_artifact` failures;
FR15 `503 read_model_unavailable`; planner fixtures without worker
`objective`; the FR09 older tool-list assertion; and the exact-inline
check-output graph-envelope limit. No full-suite claim is made.

Next: `23 — Extract general and advisory submission`. Keep completion and
recovery coordination for slice 24, and do not backport slice-23 work into
this handoff.

## Slice 23 handoff

Status: complete. Slice 23 only was implemented on top of the completed slice
22 work. Slice 24 and later slices were untouched.

Old owner -> new owner: the general and advisory runner-submission protocol is
now owned by `GeneralSubmissionOrchestrator` and the runner-facing callback
policy by `ExecutionSubmissionCoordinator` in
`src/orchestrator/graph_runtime/general_submission.py`. Dispatch supplies a
narrow `_GeneralSubmissionRuntimeAdapter`, creates the decision and general
owners once per execution, and delegates the callback. Advisory recovery-plan
decoding remains distinct from decision-v1 decoding; the existing semantic
output decoder remains the compatibility implementation used by both the
runtime adapter and direct contract tests. Completion witnessing, finalization,
and recovery coordination remain in dispatch for slice 24.

Files changed for 23:

* `src/orchestrator/graph_runtime/general_submission.py`
* `src/orchestrator/graph_runtime/dispatch.py`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* `UV_CACHE_DIR=/tmp/task-world-uv-cache uv run pytest -q
  tests/unit/test_advisory_submission.py tests/unit/test_graph_dispatch_on_output.py`
  — **120 passed**. This includes advisory output validation and record identity,
  duplicate/late callback behavior, grade treatment, retry/stop acknowledgement
  policy, and planner rejection paths.
* Runtime group, excluding the existing sandbox-blocked exact-worktree check —
  `tests/unit/test_graph_dispatch_on_output.py`,
  `tests/integration/test_graph_runner_recovery_dispatch.py`,
  `tests/integration/test_graph_submission_quality_gate.py`, and
  `tests/integration/test_graph_outbox_crash_points.py` — **162 passed, 1
  deselected**. It covers gate failures, callback staging/retries, duplicate
  acknowledgement readback, and late callbacks.
* Tools group — **211 passed** across the plan-selected Codex, MCP routing,
  reliable-plan tool exposure, advisory-submission, and MCP dispatcher smoke
  tests.
* Changed-file Ruff/format and Pyright passed (**0 errors, 0 warnings, 0
  informations**).
* Graph-projection boundary, module-import, signal-routing, and
  `git diff --check` passed.

Known baseline/environment failure: the unexcluded Runtime quality-gate test
`test_project_uv_gate_uses_disposable_virtualenv_and_exact_checkout` cannot
create `.git/worktrees/snapshot` under this Darwin sandbox (`Operation not
permitted`). The inherited baseline failures remain: 08h `command_binding:
null`; Darwin/sandbox or dependency-DNS environment failures; pre-existing 14b
command-handler introspection; FR08 declared-`semantic_artifact` failures; FR15
`503 read_model_unavailable`; planner fixtures without worker `objective`; the
FR09 older tool-list assertion; and the exact-inline check-output envelope
limit. No full-suite claim is made.

Next: `24 — Extract completion and recovery coordination`. Preserve exact
snapshot/lease witnessing and finalization boundaries. Do not start slice 24 or
later work in this task.

## Slice 24 handoff

Status: complete. Slice 24 only was implemented on top of the completed slice
23 work. Slice 25a and all later slices were untouched.

Old owner -> new owner: completion witnessing, staged-payload resolution,
finalization, and runner-recovery request choreography are now exposed through
`GraphCompletionCoordinator` in
`src/orchestrator/graph_runtime/completion.py`. `GraphDispatchExecutor` owns
the injected effectful boundary primitives and retains compatibility seams for
existing callers; the coordinator passes the existing context, lock state,
snapshot/lease identities, and recovery options without creating a second
transaction or ownership boundary. Staging remains non-terminal, witnessing
remains a durable phase after a successful runner return, and finalization
still resolves and integrity-checks the staged payload before acceptance.

The existing freshness reads and stale-command handling remain at every
boundary. Exact staged/final snapshot identities, lease identity and
generation, restart handling for durable witnesses, corrupt or mismatched
staged artifacts, unsuccessful runner returns after submission, and
cancellation drain-before-release behavior are unchanged. Recovery remains
serialized under the existing worktree lock and uses the existing outbox and
acknowledgement ordering.

Files changed for 24:

* `src/orchestrator/graph_runtime/completion.py`
* `src/orchestrator/graph_runtime/dispatch.py`
* `src/orchestrator/graph_runtime/__init__.py`
* `docs/ARCHITECTURE.md`
* `tests/unit/test_graph_completion.py`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Completion-owner contract test — `tests/unit/test_graph_completion.py` —
  **1 passed**.
* Runtime and recovery focus — `tests/integration/test_graph_decision_runtime.py`,
  `tests/integration/test_recovery_deterministic_lifecycle.py`, and
  `tests/integration/test_decision_recovery_crash_matrix.py` — **28 passed,
  1 known baseline failure**. The crash matrix alone was **4 passed**.
* Joined qualification —
  `tests/integration/test_reliable_plan_product_path_qualification.py` —
  **10 passed**.
* Changed-file Ruff and Pyright passed (**0 errors, 0 warnings, 0
  informations**). Graph-projection boundary, module-import, signal-routing,
  and `git diff --check` passed.

Known baseline failure: `test_legacy_lifecycle_remains_a_separate_compatibility_entry`
still reports `status == "failed"` in the deterministic legacy lifecycle. The
broader inherited baseline remains documented: 08h `command_binding: null`;
Darwin/sandbox or dependency-DNS environment failures; pre-existing 14b
command-handler introspection; FR08 declared-`semantic_artifact` failures;
FR15 `503 read_model_unavailable`; planner fixtures without worker
`objective`; the FR09 older tool-list assertion; and the exact-inline
check-output graph-envelope limit. No full-suite-green claim is made.

Next: `25a — Extract snapshot publication effects`. Preserve the outbox effect
order and idempotency keys; do not start 25a or later work in this task.

## Slice 25a handoff

Status: complete. Slice 25a only was implemented on top of the completed slice
24 work. Slice 25b and all later slices were untouched.

Snapshot publication is now owned by
`src/orchestrator/graph_runtime/snapshot_publication.py`, behind the existing
at-least-once outbox dispatch path. `GraphDispatchExecutor` retains its
compatibility seam and existing worktree lock/transaction ownership, while the
new effect validates and publishes the exact durable snapshot identity already
carried by the outbox item. Effect ordering, idempotency keys, CAS behavior,
reference identity, and acknowledgement boundaries are unchanged. No recovery
scheduler, public-interface change, schema change, or parallel ownership path
was added.

Files changed for 25a:

* `src/orchestrator/graph_runtime/snapshot_publication.py`
* `src/orchestrator/graph_runtime/dispatch.py`
* `src/orchestrator/graph_runtime/__init__.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Runtime group — `tests/integration/test_graph_decision_runtime.py` — **13
  passed**.
* Required file-state boundary —
  `tests/integration/test_graph_file_state_boundary.py` — **6 passed, 2
  known baseline failures** in secret-file rejection event assertions.
* Outbox crash-point coverage — `tests/integration/test_graph_outbox_crash_points.py`
  — **24 passed**.
* Runner-recovery dispatch regression coverage —
  `tests/integration/test_graph_runner_recovery_dispatch.py` — **17 passed**.
* Snapshot/boundary unit coverage —
  `tests/unit/test_graph_runner_boundary_commands.py` and
  `tests/unit/test_git_snapshot.py` — **90 passed, 1 skipped**.
* Ruff, Pyright, graph-projection boundary, module-import, signal-routing, and
  `git diff --check` passed.

Known baseline failures remain documented: the two file-state secret-rejection
assertions above, 08h `command_binding: null`; Darwin/sandbox or dependency-DNS
environment failures; pre-existing 14b command-handler introspection; FR08
declared-`semantic_artifact` failures; FR15 `503 read_model_unavailable`;
planner fixtures without worker `objective`; the FR09 older tool-list
assertion; the exact-inline check-output graph-envelope limit; and the legacy
lifecycle compatibility failure. No full-suite-green claim is made.

Next: `25b — Extract snapshot and managed-snapshot cleanup effects`. Do not
start 25b or later work in this task.

## Slice 25b handoff

Status: complete. Slice 25b only was implemented on top of the completed
slice 25a work. Slice 25c and every later slice were untouched.

Snapshot and managed-snapshot cleanup now belong to
`src/orchestrator/graph_runtime/snapshot_cleanup.py` behind the existing
at-least-once outbox dispatcher. `GraphDispatchExecutor` retains the same
worktree lock, cancellation-safe worktree boundary, stale-command retry, and
compatibility seams; it injects those narrow real collaborators into
`SnapshotCleanupEffect` rather than giving it executor or outbox ownership.
The effect validates the durable cleanup payload against the exact projected
cleanup fact before any Git/file-state change, applies either the compromised
file-state cleanup or the managed CAS ref deletion, then records the existing
acknowledgement command. Outbox rows, delivery retries, effect order,
idempotency keys, transaction boundaries, and acknowledgements are unchanged.
No recovery scheduler, schema change, public-interface change, or second
ownership path was introduced.

The managed branch retains the complete cleanup/snapshot/ref/tree/commit/node/
lease/role identity plus non-boolean generation guard and deletes only the
named, exact tree- and commit-bound ref. The regular branch retains the
compromised-record lookup, the binding guard release only through durable
cleanup acknowledgement, and the existing duplicate-acknowledgement behavior.
Retries after either physical side effect but before acknowledgement remain
safe, including cleanup of terminal/mismatch orphan refs.

Files changed for 25b:

* `src/orchestrator/graph_runtime/snapshot_cleanup.py`
* `src/orchestrator/graph_runtime/dispatch.py`
* `src/orchestrator/graph_runtime/__init__.py`
* `tests/integration/test_graph_managed_snapshot_cleanup.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Required managed cleanup integration coverage —
  `tests/integration/test_graph_managed_snapshot_cleanup.py` — **14 passed**.
  It covers exact role ordering, final blockers, mismatch/terminal orphan
  cleanup, recovery ownership, delete-before-ack duplicate delivery, mutated
  ref CAS failures and later retry, distinct refs to one commit, and startup
  cleanup retry epochs. A new public cleanup-route case proves a schema-valid
  but projection-conflicting managed outbox identity is rejected before either
  ref is deleted.
* Regular cleanup crash/binding coverage —
  `tests/integration/test_graph_outbox_crash_points.py` — **24 passed**.
* Runtime group — `tests/integration/test_graph_decision_runtime.py` — **22
  passed**, run in three bounded foreground selections because the complete
  group exceeds the terminal's 30-second output window.
* Snapshot identity coverage — `tests/unit/test_git_snapshot.py` — **35
  passed, 1 skipped**.
* Changed-file Ruff/format and Pyright passed (**0 errors, 0 warnings, 0
  informations**). Graph-projection boundary, module-import, signal-routing,
  and `git diff --check` passed.

Known baseline failures remain unchanged: the two file-state secret-rejection
assertions noted in 25a, 08h `command_binding: null`; Darwin/sandbox or
dependency-DNS environment failures; pre-existing 14b command-handler
introspection; FR08 declared-`semantic_artifact` failures; FR15 `503
read_model_unavailable`; planner fixtures without worker `objective`; the FR09
older tool-list assertion; the exact-inline check-output graph-envelope limit;
and the legacy lifecycle compatibility failure. No full-suite-green claim is
made.

Next: `25c — Extract runner recovery restoration effect`. Preserve the same
outbox ordering, exact identities, worktree ownership, and acknowledgement
boundary; do not start 25c or later work in this task.

## Slice 25c handoff

Status: complete. Slice 25c only was implemented on top of the completed slice
25b work. Slice 26 and every later slice remain untouched.

Runner recovery restoration is now owned by `RunnerRecoveryEffect` in
`src/orchestrator/graph_runtime/runner_recovery.py`, behind the existing
at-least-once outbox dispatcher. `GraphDispatchExecutor` retains outbox routing,
the shared worktree lock, transaction/acknowledgement ownership, and the
existing `runner_recovery_restorer` compatibility seam; it injects those narrow
real collaborators into the effect. Its `_dispatch_runner_recovery` method is
now only a compatibility delegate, so `_run_agent` continues to coordinate its
named submission, completion, snapshot, cleanup, and recovery collaborators
rather than reimplementing the recovery restoration behavior.

The new effect retains durable request validation before the physical boundary,
the exact execution/node/lease/generation/baseline snapshot/tree/ref/commit
identity checks, the owned-baseline guard, selective versus full-baseline
restoration, proof construction, stale-command retry, and the existing
`complete_runner_recovery` acknowledgement/rejection handling. It uses the
executor-owned cancellation-safe worktree boundary. Thus retries after the
physical restoration but before acknowledgement reapply only the same durable
intent; effect order, idempotency keys, compromised-binding protections,
orphan cleanup, ownership, and public interfaces are unchanged. No parallel
recovery scheduler, schema change, or second transaction/ownership path was
introduced.

Files changed for 25c:

* `src/orchestrator/graph_runtime/runner_recovery.py`
* `src/orchestrator/graph_runtime/dispatch.py`
* `src/orchestrator/graph_runtime/__init__.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Pre- and post-edit runner-recovery dispatch coverage —
  `tests/integration/test_graph_runner_recovery_dispatch.py` — **17 passed**
  in each run. It exercises selective and full restoration, exact baseline
  identities, wrong/malformed requests, Git/worktree failure wrapping,
  restart and completion-append retry boundaries, concurrent finalization,
  and the shared-lock/cancellation boundary.
* Runtime group — `tests/integration/test_graph_decision_runtime.py` — **22
  passed**, in bounded foreground selections (4 + 7 + 4 + 3 + 4) because the
  complete file exceeds the terminal's 30-second output window.
* Joined qualification —
  `tests/integration/test_reliable_plan_product_path_qualification.py` — **10
  passed** in 438.27s. The first attempted joined run left stale foreground
  pytest processes after terminal-window expiry; those exact stale test PIDs
  were terminated and the suite was rerun once cleanly to completion.
* Changed Python paths — Ruff check and format check passed. Pyright passed
  with **0 errors, 0 warnings, 0 informations**.
* Graph-projection boundary, module-import, signal-routing, and `git diff
  --check` passed.

Known baseline failures remain unchanged: the two file-state secret-rejection
assertions noted in 25a, 08h `command_binding: null`; Darwin/sandbox or
dependency-DNS environment failures; pre-existing 14b command-handler
introspection; FR08 declared-`semantic_artifact` failures; FR15 `503
read_model_unavailable`; planner fixtures without worker `objective`; the FR09
older tool-list assertion; the exact-inline check-output graph-envelope limit;
and the legacy lifecycle compatibility failure. No full-suite-green claim is
made.

Next: `26 — Extract reliable-plan semantic validation`. Do not start slice 26
or later work in this task.

## Slice 26 handoff

Status: complete. Slice 26 only was implemented on top of the completed slice
25c work. Slices 27a and later are untouched.

Old owner -> new owner: reliable-plan topology, amendment topology, corrective
evidence, semantic-stage, horizon, and finalization checks now live in the pure
`src/orchestrator/graph/reliable_plan_policy.py` policy owner. The server-side
`validate_patch` entry point remains the explicit ordered coordinator: it
normalizes input, performs staleness/authority and node-contract checks, runs
structural topology and dynamic-region checks, then invokes semantic-stage and
reliable-plan policy in that order. It continues to supply structural edge
facts solely for stable policy diagnostics. Macro constructors are still
untrusted producers: the controller independently rejects a tampered macro
worker authority contract.

Files changed for 26:

* `src/orchestrator/graph/reliable_plan_policy.py`
* `src/orchestrator/graph/patch_validator.py`
* `tests/unit/test_patch_validator.py`
* `tests/unit/test_reliable_plan_execution_semantics.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Focused baseline before editing — `tests/unit/test_patch_validator.py`,
  `tests/unit/test_reliable_plan_execution_semantics.py`, and
  `tests/unit/test_successor_amendment_decision.py` — **174 passed**.
* After extraction, the same focused group passed with the two new ordering and
  trust-boundary regressions — **177 passed**. It covers accepted reliable-plan
  topologies, amendment/successor decisions, correction evidence, unchanged
  rejection diagnostics, structural-before-semantic and
  authority-before-semantic rejection order, and independent controller
  validation of tampered macro output.
* Slow joined product-path qualification — `tests/integration/test_reliable_plan_product_path_qualification.py`
  with `--run-slow` — **10 passed** in 409.28 seconds.
* Changed-file Ruff, Pyright (**0 errors, 0 warnings, 0 informations**),
  graph-projection boundary, module-import, signal-routing, and `git diff
  --check` passed.

Known baseline failures remain unchanged: the two file-state secret-rejection
assertions noted in 25a, 08h `command_binding: null`; Darwin/sandbox or
dependency-DNS environment failures; pre-existing 14b command-handler
introspection; FR08 declared-`semantic_artifact` failures; FR15 `503
read_model_unavailable`; planner fixtures without worker `objective`; the FR09
older tool-list assertion; the exact-inline check-output graph-envelope limit;
and the legacy lifecycle compatibility failure. No full-suite-green claim is
made.

Next: `27a — Extract reliable-plan horizon constructor`. Keep macro
construction separate from the policy validation boundary; do not start 27a or
later work in this task.

## Slice 27a handoff

Status: complete. Slice 27a only was implemented on top of the completed slice
26 work. Slices 27b and later are untouched.

Reliable-plan horizon construction now lives in
`src/orchestrator/graph/reliable_plan_horizon.py`. It owns the initial
discovery region and successor effectful-horizon expansion: controller-derived
operation tokens, exact requirement bindings, accepted-plan and independent
verifier resolution, dependency gates, generated worker/verifier/successor
identities, recovery planners, and terminal-horizon handoff. It receives the
canonical low-level operation builders through a frozen, typed collaborator
set, so the existing operation definitions are reused without moving
amendment/correction or finalization construction ahead of their slices.

`src/orchestrator/graph/macros.py` remains the typed planner tool boundary:
`ConstructReliablePlanRegionArgs`, the macro catalog entry, and the exported
`compile_reliable_plan_region_ops` entry point are unchanged. It validates the
untrusted macro arguments, delegates to the new horizon constructor, and keeps
decision-successor binding at the macro boundary. The patch validator remains
the independent ordered authority and semantic validation path. Planner policy
and prompts were not changed.

Files changed for 27a:

* `src/orchestrator/graph/reliable_plan_horizon.py`
* `src/orchestrator/graph/macros.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Focused constructor, macro, horizon-template, patch-validation, and
  tool-catalog coverage — `tests/unit/test_graph_macros.py`,
  `tests/unit/test_reliable_plan_region_constructor.py`,
  `tests/unit/test_graph_horizon_templates.py`,
  `tests/unit/test_patch_validator.py`, and
  `tests/unit/test_reliable_plan_tool_exposure.py` — **151 passed**. This
  exercises ordered operations, stable generated identities independent of
  transport patch ID, controller-owned authority/snapshot bindings, preserved
  tool-catalog routing, and rejection behavior; patch validation separately
  rejects malformed or unauthorized constructor output.
* Joined product-path qualification —
  `tests/integration/test_reliable_plan_product_path_qualification.py` with
  `--run-slow` — **10 passed** in **498.36s**.
* Changed-path Ruff check and format check passed. Pyright passed with **0
  errors, 0 warnings, 0 informations**.
* Graph-projection boundary, module-import, signal-routing, and `git diff
  --check` passed.

Known baseline failures remain unchanged: the two file-state secret-rejection
assertions noted in 25a, 08h `command_binding: null`; Darwin/sandbox or
dependency-DNS environment failures; pre-existing 14b command-handler
introspection; FR08 declared-`semantic_artifact` failures; FR15 `503
read_model_unavailable`; planner fixtures without worker `objective`; the FR09
older tool-list assertion; the exact-inline check-output graph-envelope limit;
and the legacy lifecycle compatibility failure. No full-suite-green claim is
made.

Next: `27b — Extract amendment and correction construction`. Do not start 27b
or later work in this task.

## Slice 27b handoff

Status: complete. Slice 27b only was implemented on top of the completed slice
27a work. Slices 27c and later were untouched.

Amendment and correction construction now lives in
`src/orchestrator/graph/reliable_plan_amendment.py`. The module owns the
controller-derived amendment handoff and evidence-bound corrective-region
construction through a frozen typed collaborator set. It preserves ordered
operations, generated identities, exact requirement and authority bindings,
correction evidence selection, stale-topology retirement, and rejection
behavior. `macros.py` remains the typed planner/catalog boundary and retains
the public macro argument models and exported compiler entry points as thin
compatibility facades. Planner policy, prompts, finalization construction, and
blocker construction were not changed.

Files changed for 27b:

* `src/orchestrator/graph/reliable_plan_amendment.py`
* `src/orchestrator/graph/macros.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Required focused group — `tests/unit/test_graph_macros.py`,
  `tests/unit/test_reliable_plan_region_constructor.py`,
  `tests/unit/test_graph_horizon_templates.py`, and
  `tests/unit/test_patch_validator.py` — **137 passed**.
* Additional amendment/correction and catalog coverage —
  `tests/unit/test_reliable_plan_tool_exposure.py`,
  `tests/unit/test_successor_amendment_decision.py`, and
  `tests/unit/test_gap_correction_decision.py` — **59 passed**.
* Joined product-path qualification —
  `tests/integration/test_reliable_plan_product_path_qualification.py` with
  `--run-slow` — **10 passed** in **460.68s**.
* Ruff, Pyright (**0 errors, 0 warnings, 0 informations**),
  graph-projection boundary, module-import, signal-routing, and
  `git diff --check` passed.

Known baseline failures remain unchanged: the two file-state secret-rejection
assertions noted in 25a, 08h `command_binding: null`; Darwin/sandbox or
dependency-DNS environment failures; pre-existing 14b command-handler
introspection; FR08 declared-`semantic_artifact` failures; FR15
`read_model_unavailable`; planner fixtures without worker `objective`; the
FR09 older tool-list assertion; the exact-inline check-output graph-envelope
limit; and the legacy lifecycle compatibility failure. No full-suite-green
claim is made.

Next: `27c — Extract finalization construction`. Do not start 27c or later
work in this task.

## Slice 28 handoff

Status: complete. Slice 28 only was implemented on top of completed slices
27a–27c. Slices 29 and later were untouched.

Disposable qualification infrastructure now has one runtime owner:
`src/orchestrator/graph_runtime/reliable_plan_qualification_fixtures.py`.
It owns real SQLite/controller setup, the committed disposable Git worktree,
executable batch oracles, and construction of the scripted decision-v1 runner.
`reliable_plan_scenarios.py` retains scenario manifests, observations, receipt
issuance, and qualification logic; its scenario probe subclasses the runtime
fixture only to add scenario-specific seed/activate/read operations.
`joined_reliable_plan_driver.py` retains case manifests, outcome assertions,
and the real GraphRunDriver/controller/dispatcher traversal, but now consumes
the extracted Git/oracle/scripted-runner constructors.

No qualification result is cached: each call creates a new worktree and
SQLite state, drives the live signal-consumer/GraphRunDriver path, and derives
the receipt from accepted output records. Qualification identity binding,
registered case identities, and server-owned one-use grant consumption remain
unchanged; the production API invocation remains covered by the qualification
suite. Further scenario-family splitting was deliberately deferred.

Files changed for 28:

* `src/orchestrator/graph_runtime/reliable_plan_qualification_fixtures.py`
* `src/orchestrator/graph_runtime/reliable_plan_scenarios.py`
* `src/orchestrator/graph_runtime/joined_reliable_plan_driver.py`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* `tests/unit/test_reliable_plan_evaluation.py` — **41 passed**.
* Changed-path Ruff check and format check — passed. Pyright — **0 errors, 0
  warnings, 0 informations**.
* Graph-projection boundary, module-import, signal-routing, and `git diff
  --check` — passed.
* `tests/integration/test_reliable_plan_product_path_qualification.py` with
  `--run-slow` — **10 passed**. This includes the real joined
  GraphRunDriver/controller/dispatcher traversal, contract-identity readback,
  and the server API's one-use grant-consumption/forgery rejection path.

Known baseline failures remain unchanged: the two file-state secret-rejection
assertions noted in 25a, 08h `command_binding: null`; Darwin/sandbox or
dependency-DNS environment failures; pre-existing 14b command-handler
introspection; FR08 declared-`semantic_artifact` failures; FR15
`read_model_unavailable`; planner fixtures without worker `objective`; the
FR09 older tool-list assertion; the exact-inline check-output graph-envelope
limit; and the legacy lifecycle compatibility failure. No full-suite-green
claim is made.

Next: `29 — Remove the config-to-graph path-validation dependency`. Do not
start 29 or later work in this task.

## Slice 27c handoff

Status: complete. Slice 27c only was implemented on top of the completed slice
27b work. Slices 28 and later were untouched.

Finalization construction now lives in
`src/orchestrator/graph/reliable_plan_finalization.py`. The module owns the
ordered final acceptance, independent audit, and final-gate topology through a
frozen typed collaborator set. It preserves generated identities, batch report
authority bindings, passed-result selectors, operation ordering, and rejection
behavior. `macros.py` remains the typed planner/catalog boundary and retains
its existing compiler entry points as thin compatibility facades. Planner
policy and prompts were not changed; patch validation remains independently
exercised by the existing validator coverage.

Files changed for 27c:

* `src/orchestrator/graph/reliable_plan_finalization.py`
* `src/orchestrator/graph/macros.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Required focused group — `tests/unit/test_graph_macros.py`,
  `tests/unit/test_reliable_plan_region_constructor.py`,
  `tests/unit/test_graph_horizon_templates.py`, and
  `tests/unit/test_patch_validator.py` — **137 passed**.
* Catalog-entry-point coverage — `tests/unit/test_reliable_plan_tool_exposure.py`
  — **14 passed**.
* Joined product-path qualification —
  `tests/integration/test_reliable_plan_product_path_qualification.py` with
  `--run-slow` — **10 passed** in **462.50s**.
* Ruff and Pyright (**0 errors, 0 warnings, 0 informations**),
  graph-projection boundary, module-import, signal-routing, and
  `git diff --check` passed.

Known baseline failures remain unchanged: the two file-state secret-rejection
assertions noted in 25a, 08h `command_binding: null`; Darwin/sandbox or
dependency-DNS environment failures; pre-existing 14b command-handler
introspection; FR08 declared-`semantic_artifact` failures; FR15
`read_model_unavailable`; planner fixtures without worker `objective`; the
FR09 older tool-list assertion; the exact-inline check-output graph-envelope
limit; and the legacy lifecycle compatibility failure. No full-suite-green
claim is made.

Next: `28 — Isolate qualification fixtures without losing the production path`.
Do not start 28 or later work in this task.

## Slice 29 handoff

Status: complete. Slice 29 only was implemented on top of completed slice 28.
Slice 30 and deferred work were untouched.

`canonical_authority_pattern` now lives in
`src/orchestrator/config/path_validation.py`, a config-owned pure validation
module. `config/models.py` uses that module directly, eliminating its local
config-to-graph import. The public `orchestrator.config` facade exports the
validator, and `graph/cache_authority.py` imports it through that facade so
`orchestrator.graph.canonical_authority_pattern` remains the same compatibility
callable. Importing the config facade before graph succeeds without an eager
cycle. Cache-authority policy models, policy canonicalization/hashing, and
matching remain graph-owned.

Files changed for 29:

* `src/orchestrator/config/path_validation.py`
* `src/orchestrator/config/models.py`
* `src/orchestrator/config/__init__.py`
* `src/orchestrator/graph/cache_authority.py`
* `tests/unit/test_config_models.py`
* `docs/ARCHITECTURE.md`
* `docs/reviews/architecture-simplification-2026-09-16-progress.md`

Evidence:

* Required focused suite — `tests/unit/test_config_models.py`,
  `tests/unit/test_cache_authority.py`,
  `tests/unit/test_cache_authority_chain.py`, and
  `tests/unit/test_graph_file_state.py` — **146 passed**.
* The config/graph facade identity import check passed, covering accepted
  patterns and the absence of an eager import cycle. The focused cache-authority
  suites preserve rejection messages and policy-hash behavior.
* Ruff and Pyright — **0 errors, 0 warnings, 0 informations** — passed.
  Graph-projection boundary, module-import, signal-routing, and `git diff
  --check` passed.

Known baseline failures remain unchanged: the two file-state secret-rejection
assertions noted in 25a, 08h `command_binding: null`; Darwin/sandbox or
dependency-DNS environment failures; pre-existing 14b command-handler
introspection; FR08 declared-`semantic_artifact` failures; FR15
`read_model_unavailable`; planner fixtures without worker `objective`; the
FR09 older tool-list assertion; the exact-inline check-output graph-envelope
limit; and the legacy lifecycle compatibility failure. No full-suite-green
claim is made.

Next: `30 — ...`. Do not start slice 30 or deferred work in this task.

## Slice 30 handoff

Status: complete. Slice 30 was documentation/evidence only; no product behavior or execution path was changed. Deferred work and all post-30 work remain untouched.

Decision document:

* [Legacy-engine decision record](architecture-simplification-2026-09-16-legacy-engine-decision.md)

Recommendation: retain both engines for now. Do not retire legacy execution or change new-run routing based on structural similarity.

Evidence sources: the decision record cites the plan, repository architecture,
original/event-driven/decision-runtime intent docs, and actual legacy and graph
owners/tests for conditional/repeated steps, manual gates, scripts/checks,
fan-out/oversight, clarifications, recovery, worktrees, completion/merge,
and REST/MCP callers. It distinguishes demonstrated engine-local behavior
from structural similarity and records historical resume/readback boundaries
for each area.

Validation: all relative links in the decision record resolve, git diff
--check passes, and the slice diff contains only the decision document and
this progress handoff. No full suite was run because this slice changes
documentation only; previously recorded baseline failures are unchanged and
were not used as parity evidence.

No product code, execution defaults, runner selection, legacy
execution/readback, or deferred work was changed.

## Final deferred-work and series-completion audit

Status: complete. This audit covers the numbered series `00` through `30` and
is documentation-only. It does not authorize or begin any deferred work.

### Audit conclusion

The central recommendation was met: the refactor now gives the principal
graph behaviors clearer owners, and production callers use those owners while
the former large implementations or duplicate bodies have been removed where
the slice required it. The result is a responsibility reduction, not a claim
that every large file or every architectural dependency has disappeared.

The recommendations map to the completed source as follows:

* **Graph commands:** the old `graph/_commands.py` implementation and alias
  layer are gone. The explicit command registry remains, with lifecycle,
  scheduling, callbacks, records, patches, boundary handling, event
  emission, and final-gate/recovery policies in their named owners.
* **Graph reads, writes, and presentation:** API schemas and bounded
  presenters, runtime readers, and transaction-scoped maintained writers now
  have separate owners. `GraphEventStore.append_events` remains the
  transaction coordinator, and the projection storage boundary remains
  enforced rather than being widened.
* **Execution coordination:** process ownership, check execution, per-runner
  execution state, decision/general submission, completion, snapshot effects,
  and runner recovery now have named runtime owners. Staging, witnessing,
  authority freshness, outbox ordering, cancellation draining, and worktree
  ownership remain explicit.
* **Tool and decision boundaries:** the graph tool catalog is shared by the
  transport adapters; authored decision contracts, family logic, reliable-plan
  policy, and reliable-plan constructors are separated while independent
  validation remains in place.
* **UI duplication:** task-detail content, trace accounting, dialog framing,
  and the run board have shared owners while shell-specific loading,
  navigation, expansion, and modal behavior remain local.
* **Dependency direction:** the config-owned path validator removes the
  config-to-graph validation dependency while retaining the graph compatibility
  export. The broader import-enforcement and facade-pruning recommendation
  remains deferred.
* **Legacy execution:** slice 30 produced the sourced decision record. Both
  engines remain supported for now; defaults, runner selection, legacy
  execution, and historical readback were not changed.

### Compatibility facades that remain intentionally

The remaining facades are compatibility delegates, not parallel behavior
owners. They remain because callers, public exports, or transport contracts
still use them:

* `orchestrator.graph` and other top-level `__init__.py` modules preserve
  public imports for moved command, decision, macro, catalog, and runtime
  symbols.
* `graph/macros.py` remains the typed planner/tool-catalog boundary and keeps
  the existing reliable-plan compiler entry points while delegating
  construction to the three reliable-plan constructor modules.
* `GraphEventStore` retains reader and writer entry points as thin delegates;
  the append transaction and separately invoked maintenance transactions keep
  their existing ownership.
* `GraphDispatchExecutor` retains compatibility delegates and collaborator
  injection points for extracted process, check, submission, completion,
  snapshot, cleanup, and recovery behavior.
* `graph/cache_authority.py` retains the graph-facing
  `canonical_authority_pattern` export while the implementation is owned by
  `config/path_validation.py`.
* Legacy REST/MCP surfaces and graph-native REST/MCP surfaces remain explicit
  engine boundaries. They are not aliases and must not be silently redirected.

### Independent behavior owners reduced

The completed series reduced independent implementations for command bodies,
transport tool schemas, decision-family dispatch, reliable-plan construction
and validation, API view rendering, bounded store reads, maintained read-model
writes, runtime side effects, and execution submission/completion. The
remaining large files are still coordinators or deliberately bounded policy
owners; their line counts were not treated as acceptance criteria.

### Useful deferred follow-ups

The following remain useful only as separately scoped designs or approved
implementation series:

* consolidate graph/runner prompt wording and ownership;
* revisit projection storage/reducer factoring without weakening the current
  five-file boundary;
* broaden import enforcement and prune public facades after a caller audit;
* address DB/workflow and envfile/workflow dependency inversion with injected
  ports;
* audit remaining API/store view families and any further compiler/model
  factoring;
* reorganize oversized tests only where it preserves recovery, negative, and
  joined coverage; and
* pursue legacy-engine consolidation or retirement only through the staged
  evidence contract in the decision record. Its first gate is graph feature
  closure for routine conditions/repeats and script-only tasks, followed by
  dual-path, historical-compatibility, caller-migration, operational, and
  rollback evidence.

No new slice was invented, and none of these follow-ups was started.

### Preserved baseline caveats

The known baseline failures and environment caveats remain recorded rather
than being reclassified as successes: the 08h `command_binding: null`
callback failure; the file-state secret-rejection assertions; Darwin,
sandbox, and dependency-DNS environment failures; the pre-existing 14b
handler-introspection failure; FR08 declared-`semantic_artifact` failures;
FR15 `read_model_unavailable` (`503`); planner fixtures without worker
`objective`; the FR09 older tool-list assertion; the exact-inline check-output
graph-envelope limit; and the legacy lifecycle compatibility failure. No
full-suite-green claim is made.

### Final documentation and structural validation

The decision-record link to the plan, its cited repository paths/tests, and
the progress links were checked against the current worktree. The final audit
also ran `git diff --check`, the graph-projection boundary checker, the module
import checker on changed production Python paths, and the signal-routing
checker on changed Python paths; those checks passed. Running the import
checker across every changed Python file additionally reports three test-only
imports from `orchestrator.api.presenters`; this audit did not alter those
tests because it is documentation-only. These checks are structural
validation and do not replace the focused evidence recorded in the slice
handoffs.

## Follow-up remediation audit — 22 September 2026

Status: complete. This audit supersedes the stale failure inventory immediately
above for the required F01–F09 work in
`architecture-simplification-follow-up-2026-09-22.md`. Execution defaults,
runner selection, live database state, and the retained legacy engine were not
changed.

### Completed behavior and ownership work

* General submission now reads a fresh projection through a checked runtime
  dependency. Typed decision budget and delivery-conflict errors retain their
  original diagnostic and non-correctable stop semantics.
* A durable runner-facing conflict test proves that one trusted delivery
  identity cannot carry different content: it invokes the stop hook, creates
  no accepted decision record, and remains single-effect after restart and
  recovery.
* Dispatch and lifecycle fixtures use their current injected dependencies and
  `CommandInvocation` contract. Domain-invalid FastMCP/Codex macro proposals
  reach bounded controller rejection diagnostics while malformed transport
  envelopes remain adapter errors.
* Normal and reattached general submissions use one staging algorithm. The
  dead post-return handler body and class-identity override inspection are
  gone.
* `completion.py` owns witness validation, staged-payload integrity,
  finalization, and recovery through typed lower-level services. The four
  executor completion forwarding methods are removed.
* `GraphMaintainedReadModelWriter` owns node-detail, checkpoint/snapshot,
  usage, and archival write algorithms without committing independently. The
  node-detail reducer/helper closure moved with the writer, all 17
  `maintained_*` store aliases were removed, and shared packing/read-contract
  primitives now have direct names. `GraphEventStore` retains transaction and
  event/outbox ordering ownership.
* Presenter tests import through `orchestrator.api`; the architecture guide now
  describes the ten canonical public modules, the `artifacts` and
  `graph_runtime` compatibility surfaces, the executor shim, and the present
  import-checker scope accurately.
* FR08 semantic-repair fixtures declare their required typed outputs, while
  negative policy coverage remains. FR15 explicitly advances maintained
  archival state before public readback; no request-time replay or empty-view
  fallback was added.

### Validation

* Focused submission/dispatch/completion suite: **165 passed**.
* Completion, recovery-dispatch, crash-barrier, and runner E2E suite:
  **48 passed**.
* Writes/Reads maintained-model selection: **75 passed, 99 deselected**.
* Ten-file immutable projection closure: **809 passed**.
* FR08, FR14, FR15, and runner E2E acceptance: **36 passed**.
* Planner dispatch, macro MCP, API facade, and node-detail boundary set:
  **94 passed**.
* The no-model deterministic lifecycle completed with seven finalized
  executions, exact candidate readback, zero active leases, and zero pending
  outbox items.
* Ruff, full Pyright, graph-projection boundaries, module imports, and signal
  routing pass.

The final restricted default-suite run recorded **6,523 passed, 13 failed,
5 skipped**. One failure was an obsolete mirror guard that still inspected a
removed private store helper; it was migrated to the public writer-owned
primitive and its complete file then passed **8 tests**. The other 12 were the
documented host-capability denials: two Darwin process inspections, one
dependency-index fetch, eight loopback HTTP listeners, and one Git worktree
metadata write. A bounded rerun with those capabilities enabled collected 13
tests and passed all 13. There are therefore no known product failures in the
completed follow-up scope; the restricted full-run result remains recorded
rather than being mislabeled as an all-green sandbox run.

The durable status/evidence ledger is
`architecture-simplification-follow-up-ledger-2026-09-22.md`. No P3 design
candidate from the review was started.
