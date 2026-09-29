# Legacy removal ledger

This ledger tracks the deletion waves specified in `LEGACY_REMOVAL_PROMPT.md`.
All work is on branch `legacy-removal` in `worktrees/legacy-removal`. The live
`orchestrator.db` and run worktrees have not yet been modified.

## Baseline and Wave 0

| Measure | Starting state |
|---|---|
| Starting commit | `a4134972b250f4513b83ebcde49ecebd36daded0` |
| Non-legacy production importers of legacy modules | 65 (`legacy_deps.py --names`) |
| Import-linter forbidden import violations | 61 (includes indirect paths through package barrels) |
| `make test` | Pass: 7,649 Python passed, 5 skipped; 71 graph qualification passed; 504 UI tests passed |
| `uv run pyright` | Pass: 0 errors, 0 warnings |
| Graph-only deterministic smoke | Pass: `completed`, 7 finalized executions, 0 active leases, 0 owned processes |

Wave 0 adds the `import-linter` dev dependency and a forbidden-import contract
for graph packages against the initial `LEGACY_PREFIXES` inventory. The
contract is run manually until its violations reach zero. The review prompt,
decisions, and dependency report tool were copied into this worktree because
they were present only in the source checkout and are needed to execute the
work here.

No production code, tests, or routines have been removed in Wave 0.

### Open product decision

The create-run UI sends `execution_mode`. The dashboard, run detail, graph
panel, review, recovery and activity views read `run.steps[].tasks[]`. Wave 2c
therefore required the owner's choice before graph run creation stops writing
those rows. The owner chose to remove the rows now and serve equivalent
graph-derived data through the existing API response.

### Wave tracking

| Wave | Starting commit | Ending commit | Importers before → after | Deleted tests | Ported tests | Result |
|---|---|---|---|---|---|---|
| 0 | `a4134972` | `79d086e2` | 65 → 65 | 0 | 0 | Passed; pre-commit hooks passed |
| 1 | `79d086e2` | `eb2500d3` | 65 → 48 | 0 | 0 | `make test`, Pyright, Ruff, boundary checker and pre-commit passed |
| 2a | `eb2500d3` | `042a4a3b` | 48 → 41 | 0 | 2 | `make test`, Pyright, Ruff, graph qualification, and boundary checks passed |
| 2b | `042a4a3b` | `91f391cd` | 41 → 41 | 0 | 0 | All required gates and 3 slow driver cases passed; pre-commit passed |
| 2c | `91f391cd` | `cd9a2c6e` | 41 → 41 | 0 | 2 | `make test`, separate graph qualification, Pyright, Ruff and boundaries passed |
| 3a (MCP) | `cd9a2c6e` | `686153fd` | 41 → 39 | 46 tests in 5 files, plus 1 test in a retained file | 1 file (3 tests) | `make test`, separate qualification, Pyright, Ruff and boundaries passed |
| 3b (routines) | `686153fd` | `db434a42` | 39 → 39 | 12 tests in 1 file, plus 2 tests in retained files | 0 | `make test`, standalone qualification, Pyright and Ruff passed |
| 3c (CLI start) | `db434a42` | `65c1d4e4` | 39 → 39 | 0 | 1 test | `make test`, standalone qualification, Pyright and Ruff passed |
| 3d (task prompt) | `65c1d4e4` | `504382a1` | 39 → 35 | 7 tests in 1 file, 22 in retained files | 0 (1 new route check) | `make test`, standalone qualification, Pyright and Ruff passed |
| 3e (step approval) | `504382a1` | `b8e19c87` | 35 → 34 | 11 tests in 2 retained files | 1 route test | `make test`, standalone qualification, Pyright and Ruff passed |
| 3f (manual skip) | `b8e19c87` | `93f99011` | 34 → 33 | 19 tests in 2 files, 10 in retained files | 0 (1 new route check) | `make test`, standalone qualification, Pyright and Ruff passed |
| 3g (recover route) | `93f99011` | `873b59e3` | 33 → 33 | 4 tests in 1 file, 9 tests in retained files, 2 parameterized cases | 0 (1 new route check) | `make test`, standalone qualification, Pyright and Ruff passed |
| 3h (verification route) | `873b59e3` | `d99352ad` | 33 → 33 | 15 tests in 4 files, 16 in retained files | 4 | `make test`, standalone qualification, Pyright and Ruff passed |
| 3i (submit route) | `d99352ad` | `f84c2940` | 33 → 33 | 2 tests in 2 files, 17 in retained files (one opt-in e2e) | 11 | `make test`, standalone qualification, Pyright, Ruff and pre-commit passed |
| 3j (back-merge route) | `f84c2940` | `74dc0218` | 33 → 33 | 1 superseded legacy-only test in a retained file | 22 | `make test`, standalone qualification, Pyright, Ruff and pre-commit passed |
| 3k (merge-back route) | `74dc0218` | `79308362` | 33 → 33 | 0 | 4 (plus 1 new case) | `make test`, standalone qualification, Pyright, Ruff and pre-commit passed |
| 3l (cancel route) | `79308362` | `25560074` | 33 → 33 | 11 legacy-only cases (1 whole file) | 1 (plus 1 new graph case) | `make test`, standalone qualification, Pyright, Ruff and pre-commit passed |
| 3m (pause/resume routes) | `25560074` | `da15c102` | 33 → 33 | 22 legacy-only cases (1 whole file) | 1 (plus 4 graph assertions) | `make test`, standalone qualification, Pyright, Ruff and pre-commit passed after retry |
| 4a (force-accept leaf) | `da15c102` | `3f597c1e` | 33 → 32 | 0 | 1 boundary case | `make test`, standalone qualification, Pyright, Ruff and pre-commit passed |
| 4b (merge readiness and worker) | `3f597c1e` | `a6dfd1c0` | 32 → 30 | 0 | 0 (1 new graph lease case) | `make test`, standalone qualification, Pyright, Ruff, boundaries and pre-commit passed |
| 4c (legacy startup recovery) | `a6dfd1c0` | `2f9b4997` | 30 → 30 | 5 cases in one retained file | 0 | `make test`, standalone qualification, Pyright, Ruff, boundaries and pre-commit passed |
| 4d (unused monitor recovery and shims) | `2f9b4997` | `2cd0a766` | 30 → 30 | 3 cases in two retained files | 0 | `make test`, standalone qualification, Pyright, Ruff, boundaries and pre-commit passed |
| 4e (graph conflict job) | `61e5ad3e` | `b41c33da` | 30 → 29 | 0 | 0 (3 new API cases) | `make test`, standalone qualification, Pyright, Ruff, UI, and pre-commit passed |
| 4f (graph worktree preparation) | `b41c33da` | pending | 29 → 29 | 0 | 2 test files | `make test`, Pyright and Ruff passed; standalone qualifier and commit pending |

## Wave 1: shared modules moved

The dependency report measured 65 non-legacy production importers before the
moves and 50 after the code moves. Refining `LEGACY_PREFIXES` to classify
`api.mcp.graph_dispatcher` and `runners.runtime.monitor` as shared leaves 48.
The import-linter violations fell from 61 to 57. The moves are:

| Old path | Shared home | Reason |
|---|---|---|
| `runners/execution/usage.py` | `runners/usage.py` | Graph dispatch and the legacy phase handler use the same usage extraction. |
| `runners/execution/output_batcher.py` | `runners/output_batcher.py` | `api.deps.make_graph_runner` uses the batcher. |
| `workflow/engine/errors.py` | `workflow/errors.py` | Graph finalization, runner agents and API error translation use these types. The old module remains as a compatibility export until the engine is removed. |
| Worktree command classes and handlers in `workflow/commands/run_lifecycle.py` | `workflow/worktree_commands.py` | Graph finalization uses the commit receipts. |

`workflow/commands/run_lifecycle.py` retains run creation, deletion, snapshot
expansion and task creation. Its initial snapshot event producers are tied to
an existing transition checker rule keyed to that exact path. Moving the
whole file would require a new checker exemption, so this split keeps those
producers in place pending the graph creation work in Wave 2c. No new checker
exemption was added. `api.mcp.graph_dispatcher` and
`runners.runtime.monitor` remain shared modules; the latter still has legacy
methods to remove in Wave 4.

No tests or production behavior were intentionally removed. Focused runner
tests passed (81), and focused workflow/graph/boundary tests passed (518).
The transition ownership checker, Ruff and Pyright passed. `make test` passed:
7,649 Python tests passed and 5 skipped (unchanged from baseline), 71 graph
qualification tests passed, and 504 UI tests passed. The API import smoke also
passed. There are no test reductions or new skips in this wave.

## Wave 2a: graph-owned clarifications

Starting commit: `eb2500d3`.

The test-first pin in `test_graph_activity_stream.py` exercised one answer,
a worker runtime retry (attempt 2), and verifier dispatch for the same task.
Both dispatch contexts carried the answer on unchanged source. A later
user-visible verifier prompt assertion failed before the fix because its
packet omitted `human_clarification_decisions`; the packet now includes the
field when decisions exist.

`clarification_requested` and `clarification_answered` are typed graph events
on the asking node with a task ID. Schema-23's frozen governance projection
stores the request and answer; task-scoped queries assemble decisions for
later worker and verifier nodes. Graph dispatch no longer starts a legacy
task, writes `ClarificationRequestModel`, or modifies run config. The asking
node must carry `task_id`. The request event and PAUSE signal commit together;
the answer event and identified RESUME signal commit together. The API reads
graph clarification history and pending actions from a bounded, event-filtered
projection and posts answers through the graph writer. A direct graph create
request to the legacy task endpoint returns 409; graph runners use the node
callback. The API integration test observed one pending action, answer
readback, 409 on a repeated answer, completed lifecycle, worker and verifier
prompts with the answer, and zero legacy clarification rows or config mirrors.

`workflow/agent/clarifications.py` moved to
`workflow/clarifications.py` as shared models, validation, compression, and
artifact formatting. `graph_runtime/clarifications.py` is new. The graph
projection checkpoint version rose from 22 to 23; existing checkpoints are
disposable and rebuild from graph events. The importer count fell from 48 to
41. Import-linter still reports 57 indirect forbidden paths through package
barrels. No tests were deleted. Two graph fixtures were ported from legacy
clarification rows/config to graph events (`test_graph_activity_stream.py` and
`test_graph_run_effort_accounting.py`). The canonical-event matrix added
coverage for both graph events, bringing the default Python result from
7,649 passed and 5 skipped to 7,663 passed and 5 skipped. Graph
qualification remained 71 passed and UI tests 504 passed.

The first full gate found five failures: missing flexible-JSON field coverage,
clarification tool visibility without a runtime mapping, unbounded event reads
from evidence digest, and effort accounting still expecting a legacy row. The
projection now uses typed immutable nested values, the tool requires both a
mapped task and an explicit node task ID, readback pages only clarification
events, and effort counts graph request events. Each observed failure passed
its focused rerun. A subsequent `make test` passed 7,663 Python tests with
5 skips, 71 graph qualification tests, and 504 UI tests. A separate
`make test-graph-qualification` passed all 71 cases. Pyright reported 0
errors; Ruff lint, transition ownership, and graph projection boundaries
passed. The Wave 2a commit is `042a4a3b2`.

## Wave 2b: graph-owned lifecycle entry points

Starting commit: `042a4a3b2`.

The new `GraphRunLifecycleService` enqueues the same durable start, pause,
cancel, and resume signals and reads the graph lifecycle view. The API injects
its configured signal transport, preserving test and production transport
selection. Graph API routes, CLI start, driver pause and shutdown, and graph
clarification pending-action readback now use the graph service. The driver no
longer invokes `WorkflowService` for run readback or lifecycle requests. The
shared runner admission check moved out of the legacy service. The API still
returns `202` before signal application and uses the graph lifecycle view for
status and action availability.

A test-first graph-service acceptance case failed on import before the new
service existed, then passed with draft-row and pending-activation readback.
Focused lifecycle, start-routing, run API, and evidence-digest integration
tests passed (116). Pyright reported zero errors; Ruff and graph lifecycle
boundary checks passed. The dependency inventory remains 41 and the manual
import-linter contract reports 57 indirect violations through package barrels;
no test was deleted or ported. The default Python suite passed 7,664 tests
with 5 skips; graph qualification passed 71 tests and UI passed 504 tests.
Three selected slow driver tests covering stale compatibility rows, crash
pause, and invalid budget pause passed. The Wave 2b commit is `91f391cdc`.

## Wave 2c: graph creation without legacy steps and tasks

Starting commit: `91f391cdc`. The owner chose graph-derived data in the
existing API response. A test-first API case failed with one persisted graph
step row. Graph `build_create_run_command` now emits only the run creation
event; it does not create step or task events or their projection rows. The
API uses the embedded routine for titles, structure, requirements, and retry
limits, and the bounded graph projection for task status and planner progress.
Pending clarification actions come from graph events. Graph lifecycle view
continues to own run status, pause reason, and available actions. The list,
detail, create, start, pause, cancel, and resume responses all use this shape.
One graph qualification case drives a worker and verifier to completion, then
checks HTTP step/task status with no persisted legacy rows.

The first full default suite found seven failures. Four tests were legacy
repeat/skip or replay fixtures whose bare `Run` defaulted to graph; they now
select legacy explicitly until those tests are retired with the legacy code.
The legacy MCP test now asserts the graph task tool rejects a run with no
legacy task row. Two boundary checks exposed a stale workflow-status fallback
and an in-place presentation status write; both were removed. Two slow graph
tests were ported to graph clarification facts and no-row assertions. The
seven focused regressions and both slow graph cases passed after repair. No
tests were deleted. The legacy-only `db/access/mutations.py:save_run` helper
can still write rows for compatibility tests; production graph creation goes
through the event command. The dependency count remains 41 and the manual
import-linter contract still reports 57 indirect violations. The run-list
endpoint batch-reads embedded plans without reloading full run action logs or
including full plans in list responses.
`make test` passed 7,665 Python tests with 5 skips, 72 graph qualification
tests, and 504 UI tests. Pyright reported zero errors; Ruff and boundary
checks passed. The separate `make test-graph-qualification` passed 72 tests.
The wave commit is `cd9a2c6e7`.

## Wave 3a: legacy MCP transport

Starting commit: `cd9a2c6e7`. The legacy `/mcp` and `/mcp-scoped` mounts,
session-per-call handler, server, tool definitions, and clarification tool
schema were deleted. `api/mcp/graph_dispatcher.py`, the `/mcp-graph/{token}`
mount, its bearer-token middleware, and the graph callback tools remain. The
API public barrel no longer exports the removed legacy MCP symbols. The graph
MCP auth tests now exercise the actual graph mount, including 401 for missing
and invalid credentials and dispatcher readback after valid authentication.

| Deleted test file | Tests | Reason category |
|---|---:|---|
| `tests/integration/test_mcp.py` | 24 | Legacy-only behaviour: `WorkflowService` MCP tools and mount |
| `tests/integration/test_mcp_server.py` | 6 | Legacy-only behaviour: old FastMCP server |
| `tests/integration/test_mcp_sse.py` | 5 | Legacy-only behaviour: `/mcp` and `/mcp-scoped` transports |
| `tests/unit/mcp/test_phase_filtering.py` | 7 | Legacy-only behaviour: old server phase allow lists |
| `tests/unit/test_mcp_tool_definitions.py` | 4 | Legacy-only behaviour: old tool catalog and clarification schema |

One additional legacy-only prompt/catalog parity test was removed from the
retained `tests/unit/test_cli_agent.py`. Three tests in
`tests/integration/test_api_auth.py` were ported to graph MCP. The test count
fell by 47, from 7,665 passed/5 skipped to 7,618 passed/5 skipped; graph
qualification remained 72 passed and UI remained 504 passed. The dependency
inventory fell from 41 to 39. The manual import-linter contract remains at
57 indirect violations through the shared package barrels. API import smoke,
Pyright (0 errors), Ruff, and module import boundaries passed. A restricted
test run hit OS permission errors in process inspection and local socket tests;
the full rerun with those permissions passed without code changes. No modules
were moved in this wave. The separate `make test-graph-qualification` also
passed all 72 cases.
The wave commit is `686153fdf`.

## Wave 3b: retired routines and legacy smoke

Starting commit: `686153fdf`. The five owner-retired routine directories were
deleted: `integration-smoke`, `recovery-bounded-task`, `idea-to-plan-scoped`,
`idea-to-plan-yaml-steps`, and `super-parent`. Two planning experiment scripts
that invoked or read the retired idea-to-plan routine were deleted as well:
`scripts/run_phase1_planning_experiment.py` and
`scripts/evaluate_phase1_oversight.py`. The deterministic recovery smoke now
has one graph decision-v1 path; `run_legacy_lifecycle`, its scripted legacy
submission branch, and its private planner helper were removed. The active
routine corpus test no longer expects rejected legacy definitions.

| Deleted test file | Tests | Reason category |
|---|---:|---|
| `tests/unit/test_idea_to_plan_routine.py` | 12 | Legacy routine: exact content of the deleted `idea-to-plan-scoped` routine |

One legacy routine creation test was removed from
`tests/integration/test_graph_routine_compile.py`; its active graph compile
test remains. One legacy smoke test was removed from
`tests/integration/test_recovery_deterministic_lifecycle.py`; its graph smoke
qualification test remains. The focused corpus and graph smoke run passed 14
tests. The default count fell from 7,618 passed/5 skipped to 7,606 passed/5
skipped; graph qualification fell from 72 to 71 by removal of the legacy smoke;
UI stayed at 504 passed. The importer count stayed 39 and the manual
import-linter contract stayed at 57 indirect violations. Pyright reported
zero errors and Ruff passed. No modules were moved.

The first combined `make test` run passed the default Python suite but one
parallel joined qualification fixture timed out at the 180-second test limit.
That exact fixture passed alone in 81 seconds, and an unchanged full `make
test` rerun passed 7,606 Python, 71 graph qualification, and 504 UI tests.
The separate `make test-graph-qualification` also passed all 71 cases.
The wave commit is `db434a42c`.

## Wave 3c: CLI graph start only

Starting commit: `db434a42c`. CLI `runs start` now enqueues a graph start
signal through `GraphRunLifecycleService`; it no longer calls the synchronous
legacy `WorkflowService.apply_start_run`. During the transition, a retained
legacy draft run is rejected with a clear CLI error. `AGENTS.md` no longer
documents the retired direct-start exception. The legacy CLI start test was
ported to assert graph runner selection, draft readback before signal
application, and rejection of a repeated start request. Its 18-test CLI file
passed focused. No test file or module was deleted or moved. The importer count
and manual import-linter violations stayed 39 and 57. The default suite stayed
7,606 passed/5 skipped; graph qualification stayed 71 passed and UI stayed
504 passed. Pyright reported zero errors and Ruff passed. The first standalone
qualification attempt hit the same joined-case 180-second timeout observed in
Wave 3b; the unchanged retry passed all 71 cases in about 100 seconds.
The wave commit is `65c1d4e4b`.

## Wave 3d: legacy task prompt API

Starting commit: `65c1d4e4b`. The legacy task prompt route and its private
callback-instruction, clarification-line, and clarification-context helpers
were deleted from `api/routers/tasks.py`. The old route had advertised the
already removed `/mcp/sse` server. Agent profile roundtrip through the public
agents API remains in `test_agent_overrides.py`; its 16 legacy prompt and
lifecycle tests were removed. The full lifecycle tests retain their task
progression assertions after removal of prompt readbacks. An active legacy
task now receives 404 from the removed route, proved through the HTTP API.

| Deleted test file | Tests | Reason category |
|---|---:|---|
| `tests/integration/test_prompt_agent_system_prompt.py` | 7 | Legacy-only behaviour: builder/verifier task prompt endpoint |

The retained `tests/integration/test_agent_overrides.py` lost 16 legacy
prompt/lifecycle tests while keeping the agent-profile API test;
`test_api_tasks.py` lost five prompt-only tests; `test_api_clarifications.py`
lost one prompt-only test. All 22 are legacy-only behaviour. One new route
removal test replaced part of that coverage. No graph test was deleted or
ported. The affected integration files passed 50 tests, and the full gate
passed 7,578 Python tests with five skips, 71 graph qualification cases, and
504 UI tests (7,606 → 7,578 passed is 29 deleted plus one added). The
dependency count fell 39 → 35; import-linter remained at 57 indirect
violations. Pyright reported zero errors; Ruff passed. The standalone
`make test-graph-qualification` passed all 71 cases. No modules were moved.
The wave commit is `504382a15`.

## Wave 3e: legacy step approval route

Starting commit: `504382a15`. The legacy `POST
/api/runs/{run_id}/steps/{step_id}/approve` route was removed. CLI `runs
approve` still handles graph human gates through `/graph/decisions`; its
legacy pending-action, clarification, and step-approval branch was deleted.
The retained API test creates a legacy run, calls the removed route, observes
404, and verifies that no approval event was recorded. The graph CLI tests and
remaining direct gate-command/executor tests passed in the 12-test focused
run. No production module was moved or deleted.

Eleven tests were deleted from retained files as legacy-only behaviour: ten
route tests in `tests/integration/test_api_human_approval.py` and one CLI
legacy-approval test in `tests/integration/test_cli_approve.py`. One former
route test was ported to the 404/no-event proof. No graph test was deleted.
The default count fell from 7,578 to 7,567 passed (five skips unchanged);
graph qualification stayed at 71 and UI at 504. Importers fell 35 → 34,
while the manual import-linter contract stayed at 57 indirect violations.
Pyright reported zero errors and Ruff passed. The full `make test` gate passed.
The standalone graph qualification gate passed all 71 cases.
The wave commit is `b8e19c87b`.

## Wave 3f: legacy manual-gate skip route

Starting commit: `b8e19c87b`. The legacy `POST
/api/runs/{run_id}/steps/{step_id}/skip` route was deleted. A valid legacy
run now receives 404 at that path, proved through the HTTP API. The legacy
manual-skip continuation and skip endpoint test files were removed; direct
conditional-step tests remain. Their run fixtures now select legacy mode
explicitly until the legacy engine is deleted in Wave 6. The retained slow
conditional-step and run API tests passed 103 cases after the fixture repair.

| Deleted test file | Tests | Reason category |
|---|---:|---|
| `tests/integration/test_skip_step_api.py` | 6 | Legacy-only behaviour: manual-gate skip REST endpoint |
| `tests/integration/test_manual_skip_continuation.py` | 13 | Legacy-only behaviour: manual-skip continuation and command |

Eight slow legacy skip-route tests were removed from retained
`test_conditional_steps.py`, and two legacy skip-route tests were removed
from retained `test_api_runs.py`. One new 404 route test was added. No graph
test was deleted or ported. The default count fell 7,567 → 7,547 passed with
five skips unchanged; graph qualification stayed at 71 and UI at 504. The
importer count fell 34 → 33 while the manual import-linter contract remained
at 57 indirect violations. Pyright reported zero errors, Ruff passed, and
the full `make test` gate passed. The standalone graph qualification gate
passed all 71 cases. No modules were moved.

Wave 8 has an instruction conflict requiring an owner choice: `AGENTS.md`
forbids migration frameworks, while the removal prompt requires an Alembic
migration. The owner question is pending; earlier waves can proceed.

## Wave 3g: legacy task-rewind recovery route

Starting commit: `93f990116`. The legacy `POST /api/runs/{run_id}/recover`
route, its request and response schemas, and two unused test helpers were
deleted. An existing graph API test now expects 404 from that route, and a new
valid-run API test distinguishes the removed route from its old 409 response.
No production module was moved.

| Deleted test file | Tests | Reason category |
|---|---:|---|
| `tests/integration/test_api_runs_recover.py` | 4 | Legacy-only behaviour: task rewind through the recovery route |

Six legacy recovery tests were removed from retained `test_api_runs.py`, one
from `test_stopping_state.py`, and two `RecoverRequest` validation tests from
retained `test_api_runs_validation.py`. The retired request also contributed
two parameterized test cases; one new route check was added. No graph test
was deleted. The default count fell 7,547 → 7,533 passed with five skips
unchanged; graph qualification stayed at 71 and UI at 504. The importer count
remained 33, and the manual import-linter contract remained at 57 indirect
violations. Pyright reported zero errors, Ruff passed, and the full `make test`
gate passed. The standalone graph qualification gate passed all 71 cases.

The UI is on hold under D4, but `RecoveryPanel` and `InspectorPanel` still
call this retired route. Those controls will receive 404 until the graph UI
redesign replaces them with graph resume. This is a known product limitation
of the explicitly required route deletion, not a graph runtime regression.

## Wave 3h: legacy complete-verification route

Starting commit: `873b59e3e`. The legacy `POST
/api/runs/{run_id}/tasks/{task_id}/complete-verification` route and its stale
API route-table entry were deleted. The retained graph task-boundary test now
asserts 404 for that path. No production module moved.

| Deleted test file | Tests | Reason category |
|---|---:|---|
| `tests/integration/test_parity_linear.py` | 5 | Legacy-only behaviour: step/task state progression through legacy verification |
| `tests/integration/test_parity_revision.py` | 2 | Legacy-only behaviour: revision attempts through legacy verification |
| `tests/integration/test_parity_skip.py` | 6 | Legacy-only behaviour: conditional step skip state and verification |
| `tests/integration/test_workflow_smoke.py` | 2 | Legacy-only behaviour: task verification and activity race paths |

Sixteen legacy-route tests were removed from retained files: two in
`test_api_backward_transitions.py`, one in `test_api_escalation.py`, seven in
`test_api_full_lifecycle.py`, four in `test_api_tasks.py`, one in
`test_idempotency.py`, and one in `test_parity_pause_resume.py`. Four tests
were ported to graph fixtures: three step-response field tests in
`test_conditional_steps.py`, and a two-run graph lifecycle independence test
in `test_mixed_lifecycle_independence.py`. The latter preserves the important
graph assertions after the removed parity helper made the old coexistence
test unimportable. The focused slow conditional-step suite passed 42 cases.
No graph test was deleted.

The default count fell 7,533 → 7,502 passed with five skips unchanged. Graph
qualification stayed at 71 and UI at 504. The importer count remained 33,
and the manual import-linter contract remained at 57 indirect violations.
Pyright reported zero errors, Ruff passed, and the full `make test` gate
passed. The standalone graph qualification gate passed all 71 cases. Remaining
legacy verifier prompts in the shared CLI runner still mention the retired
route; their legacy callback branch needs removal when the runner integration
is collapsed. The UI is on hold under D4 and still has a legacy
complete-verification client method.

## Wave 3i: legacy task submit route and callback prompt

Starting commit: `d99352adc`. The legacy `POST
/api/runs/{run_id}/tasks/{task_id}/submit` route and its API route-table
entry were deleted. A graph run now gets 404 from both retired task phase
routes in the retained HTTP boundary test. The shared CLI runner no longer
advertises legacy REST or MCP callback URLs. Its graph MCP tool guidance,
scoped external MCP information, builder Git instructions, and code/oversight
verifier review instructions remain. No production module moved.

| Deleted test file | Tests | Reason category |
|---|---:|---|
| `tests/e2e/test_cli_agent_workflow.py` | 1 opt-in | Legacy-only behaviour: CLI subprocess calling legacy task REST endpoints |
| `tests/integration/test_worktree_submit_responsiveness.py` | 1 default | Legacy-only behaviour: HTTP submit hook and legacy worktree commit events |

Seventeen default test cases were removed from retained files: one legacy
activity pagination fixture (the graph activity pagination test remains),
four submit/checklist API tests in `test_api_tasks.py`, one legacy auto-verify
response test in `test_api_full_lifecycle.py`, one legacy auto-verify timing
test, one submit idempotency test, eight retired callback-prompt cases in
`test_cli_agent.py`, and one retired MCP clarification-prompt test in
`test_cli_tool_hints.py`. Eleven tests were ported to graph prompt or graph
MCP fixtures across `test_cli_agent.py`, `test_prompt_generation.py`,
`test_cli_tool_hints.py`, and the real-subprocess `test_cli_agent.py`
integration file. The retained activity lifecycle test no longer makes an
unchecked call to the deleted submit route. No graph test was deleted.

The default count fell 7,502 → 7,484 passed with five skips unchanged;
graph qualification stayed at 71 and UI at 504. The importer count remained
33, and the manual import-linter contract remained at 57 indirect violations.
Pyright reported zero errors, Ruff passed, the full `make test` gate passed,
and the standalone graph qualification gate passed all 71 cases. The UI is
on hold under D4 and still has legacy submit and verification client methods.
The removed responsiveness test was specific to the legacy HTTP submit hook;
graph recovery has a separate health-responsiveness test, but a graph
finalization hook responsiveness proof remains a future test gap.

## Wave 3j: legacy back-merge route branch

Starting commit: `f84c2940f`. `POST /api/runs/{run_id}/back-merge` now reads
the graph lifecycle and allows a paused graph run. Its legacy active/paused
branch and `WorkflowService` dependency were removed. A disposable graph-run
helper creates an actual Git worktree and accepted, started, paused graph
lifecycle for HTTP merge tests. The existing conflict API suite (16 cases),
two review API narratives, two merge-readiness narratives, and the branch
status back-merge guard were ported to this fixture. A clean graph back-merge
test replaced the superseded legacy-only clean back-merge test; the latter is
the only deleted test in this wave. The new test retains merge-commit, response
message and worktree-file assertions. No graph test was deleted. The conflict
readiness narrative checks the truthful branch disposition while paused;
forcing only the legacy run row to completed does not complete a graph run.

The focused real-Git/API suite passed 36 cases. The default suite passed
7,484 Python tests with five skips, 71 graph qualification cases, and 504 UI
tests. The standalone graph qualification passed all 71 cases. Pyright and
Ruff passed. The importer count stayed at 33; no production module moved.
The commit hooks passed. The Wave 3j commit is `74dc0218f`.

## Wave 3k: legacy merge-back route branch

Starting commit: `74dc0218f`. The merge-back route now loads through
`GraphRunLifecycleService`, requires graph execution, and uses the graph
lifecycle view for completion. No legacy run status branch remains. A graph
merge fixture creates a real Git worktree and advances an empty graph through
accepted, active and completed states using graph commands. A durable
finalization event records the accepted tree. Four retained merge-readiness
tests were ported from legacy status-row mutation to these graph facts, and
one new test splits the ready/dirty/merged sequence from the no-change and
late-write sequence so finalization-tree evidence stays truthful. The old
legacy-only setup helpers were removed from the retained test file. No tests
were deleted.

The first port exposed that `finalizing` graph runs were labelled `blocked`
by merge disposition, leaving `unfinalized` unreachable for graphs. The
classifier now reports `unfinalized` while the graph awaits its durable
receipt. The focused API suite passed all eight merge-readiness and stale-row
cases; the combined merge-readiness and conflict API run passed 23 tests.
The default suite passed 7,485 Python tests with five skips, 71 graph
qualification cases, and 504 UI tests. The standalone graph qualification
also passed all 71 cases. Pyright and Ruff passed. The importer count stayed
at 33 and no production module moved. The Wave 3k commit is `79308362a` and
its hooks passed.

## Wave 3l: legacy cancel route branch

Starting commit: `79308362a`. `POST /api/runs/{run_id}/cancel` now requires a
graph run, enqueues through `GraphRunLifecycleService`, and returns graph
lifecycle readback. It no longer pre-cancels the legacy executor, calls
`WorkflowService.cancel_run`, or consults the legacy run decision. The
existing graph signal-drain acceptance case now verifies a second cancel is
idempotent. A new graph case verifies cancel from paused through the real
signal consumer. The draft guard in `test_api_runs.py` now creates a graph run.

| Deleted test file or retained-file cases | Tests | Reason category |
|---|---:|---|
| `tests/integration/test_idempotency.py` | 1 | Legacy-only cancel; idempotency is checked in the graph signal-drain test |
| `tests/integration/test_api_clarifications.py` | 2 | Legacy task clarification rows after legacy cancellation; graph clarifications have separate coverage |
| `tests/integration/test_api_runs.py` | 2 | Legacy active/paused run cancellation; graph active and paused paths have signal-drain coverage |
| `tests/integration/test_codex_lifecycle.py` | 1 | Legacy Codex-run cancellation helper; graph runner cancellation has dedicated product coverage |
| `tests/integration/test_parity_pause_resume.py` | 2 | Legacy cancel parity against the retired lifecycle |
| `tests/integration/test_signal_queue.py` | 2 | Legacy run-status signal projection and two-run cancel flow |
| `tests/integration/test_api_full_lifecycle.py` | 1 | Legacy task start followed by legacy run cancellation |

No graph test was deleted. The default integration suite passed 1,058 tests
with four skips after these reductions. The full gate passed 7,475 Python
tests with five skips, 71 graph qualification cases, and 504 UI tests.
Pyright and Ruff passed. The importer count remains 33 because the production
module still contains other legacy branches. Standalone graph qualification
passed all 71 cases. The Wave 3l commit is `25560074d` and its hooks passed.

## Wave 3m: legacy pause and resume route branches

Starting commit: `25560074d`. `POST /api/runs/{run_id}/pause` and `/resume`
now require graph execution and use `GraphRunLifecycleService` exclusively.
The legacy run decision, direct executor pre-cancel, `WorkflowService`
mutation branch, and placeholder child-executor helper were removed from
these routes. Graph resume carries an operator request identity and accepts
only the `continue` strategy. An existing graph API test now checks that
resume from active returns 409; the pause-from-draft API guard now uses a
graph run. The graph pending-stop test checks 409 for pause, resume, and
cancel while graph cancellation is in flight.

| Deleted test file or retained-file cases | Tests | Reason category |
|---|---:|---|
| `tests/integration/test_parity_pause_resume.py` | 3 | Legacy pause/resume parity with the retired lifecycle |
| `tests/integration/test_api_runs.py` | 9 | Legacy status-row pause/resume, runner replacement and retired-run readback; graph product tests cover these contracts |
| `tests/integration/test_api_runs_codex_agent_types.py` | 1 | Legacy paused-run Codex replacement; graph dispatch replacement is covered |
| `tests/integration/test_codex_lifecycle.py` | 3 | Legacy Codex Server pause/resume transitions; graph runner tests cover them |
| `tests/integration/test_api_escalation.py` | 1 | Legacy task escalation followed by legacy run resume |
| `tests/integration/test_signal_queue.py` | 2 | Legacy status-row pause/resume signal projection |
| `tests/integration/test_stopping_state.py` | 3 | Legacy STOPPING guards that returned 409 for the wrong reason after route removal; graph pending-stop guards replace them |

No graph test was deleted. The default integration suite passed 1,036 tests
with four skips. The first `make test` run passed the 7,453 Python tests but
the joined reliable-plan graph fixture hit its 180-second timeout in a worker
process. The standalone qualification rerun passed all 71 cases in about 100
seconds. A second full `make test` run passed 7,453 Python tests with five
skips, 71 graph qualification cases, and 504 UI tests; the joined cases took
about 98 seconds. Pyright, Ruff and formatting passed. The importer count
remains 33 because the production module still serves other legacy readback
paths. The first commit hook run hit the 30-second pytest timeout in
`test_cancelled_gate_kills_process_group_and_cleans_workspace`; its focused
rerun passed in 0.56 seconds. The Wave 3m commit is `da15c1025`; every hook
passed on the normal retry.

## Wave 4a: remove the legacy force-accept API leaf

Starting commit: `da15c1025`. The `force-accept` task route is gated to
legacy execution and is the sole `AgentRunnerExecutor` use in
`api/routers/tasks.py`. Its route, request schema, executor dependency, and
re-spawn logic were deleted. The graph API boundary test now asserts 404 for
the retired route, preserving its negative contract. No tests were deleted or
production module moved. The focused task API file passed seven cases.
`make test` passed 7,453 Python tests with five skips, 71 graph qualification
cases, and 504 UI tests. Pyright and Ruff passed. The dependency inventory
fell 33 → 32. The standalone qualification passed all 71 cases. The Wave 4a
commit is `3f597c1ee`; all commit hooks passed.

## Wave 4b: graph merge-readiness and legacy worker

Starting commit: `3f597c1ee`. Merge-readiness and merge-back no longer ask
`AgentRunnerExecutor.is_running()` for graph runs. They read the graph's
bounded evidence digest and treat an active lease as an agent job. A new
integration case proves the public readiness endpoint reports `no_active_jobs`
as failed for a graph lease and passed after its release; the old executor
reported neither event and would have missed the block. Existing merge-back
integration cases remain graph-backed. `scripts/worker.py` was removed: its
only dispatch path polls SQL active runs and calls `AgentRunnerExecutor`
`spawn_for_run`, which delegates to the legacy `RunWorkflow`. No graph driver
or process registry was wired there. No test was deleted or ported; one graph
acceptance case was added. The dependency count fell 32 → 30.

`routines/temporal-alignment/routine.yaml` remains as a historical authoring
routine, although its M7 task text names the removed worker and legacy signal
handlers. It is not one of the five execution-mode-pinned routines in D9. It
has no production or test consumer of the worker entry point. Revising that
historical task definition is outside this deletion wave.

`make test` passed 7,454 Python tests with five skips, 71 graph
qualification cases, and 504 UI tests. The separate graph qualification
passed all 71 cases. Pyright reported zero errors; Ruff, formatting, API
import smoke, transition ownership, and graph projection boundaries passed.
The manual import-linter contract still reports 57 indirect violations
through package barrels. It must be run from `src/` with
`--config ../pyproject.toml`; running it at the worktree root picks up the
repository's `orchestrator/` shim and cannot resolve all source modules.
The Wave 4b commit is `a6dfd1c0b`; all hooks passed.

## Wave 4c: remove legacy startup recovery

Starting commit: `a6dfd1c0b`. The API lifespan no longer schedules
`_run_startup_recovery`, re-spawns legacy executor loops, auto-resumes
`RunModel.status` rows, or sweeps SQL-active runs for an executor heartbeat.
`_is_startup_recoverable_pause_reason` is removed. Graph startup recovery,
archival maintenance, and the child-before-parent sort they share remain.
The retained `test_startup_recovery.py` keeps its three shared sort cases;
four legacy restart/cascade cases and one `WorkflowService.apply_resume_run`
task-state case were deleted (category: legacy executor/legacy resume).
The focused unit and graph startup recovery files passed all six cases with
slow/e2e opt-in. No production module moved. The importer count remains 30
because `api/app.py` still wires the executor for other legacy paths.
The full gate passed 7,449 Python tests with five skips, 71 graph
qualification cases, and 504 UI tests. Standalone graph qualification passed
all 71. Pyright, Ruff, formatting, API import smoke, transition ownership,
and graph projection boundaries passed. Import-linter still reports 57
barrel-mediated violations.
The Wave 4c commit is `2f9b4997c`; all hooks passed.

## Wave 4d: remove unused monitor recovery and executor shims

Starting commit: `2f9b4997c`. `AgentRunnerMonitor.recover_active_runs_on_startup`
lost its last production caller in Wave 4c and is deleted. The monitor's
`on_agent_died` and `check_agent_alive` methods remain while the executor and
CLI runner still use them. The unused `orchestrator.app` and
`orchestrator.executor` re-export shims are deleted; their names are removed
from the dependency inventory and import-linter contract. Two unit cases and
one integration case testing only the retired monitor startup behavior were
deleted (category: legacy executor). No graph test was removed or ported.
The architecture guide now describes graph-only startup recovery. Focused
monitor tests passed 17 cases. The importer count remains 30.

Editing `pyproject.toml` made uv seek a fresh local package build; this
sandbox cannot resolve PyPI to fetch Hatchling. With `UV_NO_SYNC=1`, `uv run`
uses the already synchronized environment. No dependency changed, and all
test, type, lint, and hook commands still execute their normal checks.

The first `make test` run passed 7,446 Python tests with five skips. Its
joined graph qualification fixture hit the 180-second setup guard. A
standalone qualifier retry exposed an independent process-ownership test
race: it read a newly created PID file before the child wrote its digits.
That test now waits for a numeric PID, and its focused rerun passed. The
joined qualification test passed in isolation in 81 seconds. The next
standalone qualification run passed all 71 cases. The attempted
`PYTEST_XDIST_AUTO_NUM_WORKERS=4` override was ignored by this repository's
`pytest_xdist_auto_num_workers` hook, so that pass used the normal eight
workers; no case was deselected.
The full rerun passed 7,446 Python tests with five skips, 71 graph
qualification cases, and 504 UI tests. The standalone qualifier passed all
71 cases. Pyright, Ruff, formatting, transition ownership, API import smoke,
and import-linter's 57-path measurement completed. The process-ownership test
edit is a synchronization fix to a retained graph qualification case.
The Wave 4d commit is `2cd0a7661`; all hooks passed.

### Owner decisions and Wave 4e

The owner selected a graph-native conflict-resolution job for the review
action. Back-merge conflicts arise while a graph run is paused, when DAG node
scheduling is deliberately disabled. `graph_runtime/conflict_resolution.py`
therefore owns a durable auxiliary job tied to the graph run. The review POST
queues it; a runtime poller dispatches the selected runner into the run
worktree with process ownership and readback. One active job per run is enforced
by a unique database column. Restart recovery stops an identified surviving
runner; an unidentifiable host runner leaves the worktree reserved for manual
recovery. Success requires no unmerged paths and no staged conflict markers.
The UI shows pending, running, failed, and recovery-needed states. Readiness,
manual resolution, back-merge, and resume guard the active job. This new job
does not use `AgentRunnerExecutor` or `RunWorkflow` and does not advance the
paused graph lifecycle.

The owner also directed that Wave 8 use the repository's direct ORM/schema
approach, without Alembic or a migration. The owner authorized stopping the
service and modifying the live database. A backup remains required before any
live DB change. No live database has been modified yet.

Wave 4e acceptance used an actual paused graph run and Git back-merge conflict.
The review API returned 202 and one pending job; duplicate enqueue, manual
resolution, and resume returned 409 while that job owned the worktree. A
scripted runner staged a resolved file, and the API reported `completed` with
zero conflict files. Separate cases proved that an agent returning success
with unmerged paths or staged conflict markers reports `failed`. All 26
retained conflict/readiness integration cases passed. The full gate passed
7,446 Python tests with five skips, 71 graph qualification cases, and 504 UI
tests. The standalone qualifier passed all 71 cases. Pyright reported zero
errors; Ruff, formatting, and UI lint/typecheck passed. The manual importer
report fell 30 → 29 because review no longer imports the legacy executor.
The manual import-linter contract still reports 57 indirect barrel paths.

Wave 4f extracts graph start/resume worktree preparation from
`AgentRunnerExecutor` into `GraphWorktreePreparer`. The new owner retains
stale-base refusal and the operator override, creates the run worktree through
`WorktreeManager`, and records the existing worktree events through the service.
Git operations run off the API event loop. The graph signal consumer now uses
this preparer, while the old helper remains for legacy-only tests until the
executor deletion wave. The pure seed policy test was moved to the graph
runtime API, and the four real-Git seed tests now exercise graph runs. The
graph sequential product path passed with the new preparer.
Cancelled Git/file operations are joined before another owner can use the
worktree. The full gate passed 7,446 Python tests with five skips, 71 graph
qualification cases, and 504 UI tests. Pyright reported zero errors and Ruff
passed. The production legacy importer count remained 29 because the app
still constructs the legacy executor for legacy-only tests; removing that
wiring is the next wave. The standalone graph qualification also passed:
eight projection timing cases and 63 joined cases.

The Wave 4f commit is `83f499900`; all hooks passed.

Wave 4g removes the API's legacy executor construction, shutdown, and signal
runner callback, plus its dependency helpers. Graph signal delivery uses the
graph worktree preparer from Wave 4f. Three shared review and branch-status
API assertions were ported from executor-created legacy runs to real graph
worktrees; all three passed through their HTTP endpoints. The per-app state
isolation test now checks graph worktree preparers. No test file was deleted.
The production legacy importer count fell 29 → 28. The executor module remains
temporarily for direct legacy-only tests; the signal consumer's legacy branch
also remains until Wave 5. The full gate passed 7,446 Python tests with five
skips, 71 graph qualification cases, and 504 UI tests. Pyright and Ruff passed.
The manual import-linter contract still reports 57 indirect barrel paths.
The standalone graph qualification passed its eight projection timing and 63
joined cases.

The Wave 4g commit is `d90264c70`; all hooks passed.

Wave 4h deletes `runners/executor.py` and its public runner-barrel exports.
Thirteen test files were deleted: ten exercised the retired executor directly
(`test_agent_executor`, `test_executor_health_check` in integration and unit,
`test_executor_loop_invariant`, `test_gate_blocked`, `test_executor_codex`,
`test_executor_codex_lifecycle`, `test_executor_gate_logic`,
`test_executor_state_machine`, and `test_verifier_model_pinning`); three tested
legacy-only run behavior (`test_api_human_approval`, `test_fan_out`, and
`test_worktree_reset_events`). Five shared template and output-path assertions
from `test_fan_out` moved to `test_template_resolution`. Two routine-file
integration cases in `test_scaffolding` now use real graph worktree preparation.
The removed step-approval route remains covered by a route-table and HTTP 404
case in `test_retired_step_approval_route`.

The dependency report stayed 28 → 28 because the executor had no remaining
non-legacy production importer after Wave 4g. The manual import-linter paths
fell 57 → 53. `RunWorkflow`, legacy signal delivery, and its attempt storage
helpers remain for Wave 5. The final full gate passed 7,345 Python tests with
five skips, 71 graph qualification cases, and 504 UI tests. The retained
retired-route test passed separately before the full gate. Pyright and Ruff
passed. The standalone graph qualification passed its eight projection
timing and 63 joined cases.

The Wave 4h commit is `f1d421eb7`; all hooks passed.

Wave 4i removes the legacy `AgentRunnerMonitor` and its app and CLI-runner
wiring. The CLI runner's graph failure path still raises its typed execution
error for graph driver supervision, and its subprocess cleanup remains. Two
monitor test files were deleted (legacy executor/lifecycle behavior). No
shared test was deleted or ported. The real CLI runner and graph process
ownership focused suite passed 55 cases. The dependency count fell 28 → 26;
the manual import-linter measurement remained 53 indirect paths. Pyright and
Ruff passed, as did API import smoke. The full gate passed 7,328 Python tests
with five skips, 71 graph qualification cases, and 504 UI tests.
The standalone graph qualification passed eight projection timing and 63
joined cases.

The Wave 4i commit is `a40befc48`; all hooks passed.

Wave 5 starts at `a40befc48`. It removes the `RunWorkflow` signal runtime,
typed legacy signal handlers, and the legacy branch of `SignalConsumer`. The
consumer now accepts graph lifecycle obligations and acknowledges signals for
retired legacy or missing runs without applying legacy transitions. It also
removes `runners/execution/attempt_store.py`, `event_broadcaster.py`, and
`phase_handler.py`. Shared output batching and usage extraction stay in
`runners/output_batcher.py` and `runners/usage.py`.

Four test files were deleted: `test_attempt_store_event_sourcing.py` and
`test_cost_records.py` (legacy executor storage),
`test_legacy_resume_signal_episode.py` (legacy-only lifecycle), and
`test_signal_redelivery.py` (legacy-only signal fixtures). Legacy-only cases
were also removed from mixed signal, output-batching, and runner-usage test
files. Shared coverage was retained or ported: a real graph startup-redelivery
case now exercises a pending pause through the signal consumer;
`test_token_fallback_from_entries.py` exercises the shared public usage helper;
and `test_output_batching.py` retains its three direct `OutputBatcher` cases.
The graph lifecycle product suite remains intact.

The production legacy importer count fell 26 → 24. The manual import-linter
contract fell 53 → 41 indirect barrel paths. The first full run exposed five
legacy startup-redelivery tests and a graph duplicate-resume failure; after
removing the retired fixtures and adding graph startup proof, the full Python
suite passed 7,284 cases with five skips. The graph duplicate-resume case
passed in the rerun and both isolated checks. The full gate also passed 71
graph qualification cases and 504 UI tests. Pyright reported zero errors;
Ruff and formatting passed. The standalone qualifier passed eight projection
timing and 63 joined cases. The shared signal transport and graph consumer
remain; there is no new owner decision needed for this wave.

The Wave 5 commit is `ccf8ffb9b`; all hooks passed.

Wave 6a starts at `ccf8ffb9b`. It removes the legacy
`RunLifecycleProjector` and its terminal-state guard from
`EventSignalTransport`. The transport now only persists signal intent. Graph
start, pause, cancel, and resume still check the canonical lifecycle view
before enqueueing. The projector was removed from wired event stores, startup
bootstrap, CLI rebuild, and journal restore. Its unit test file was deleted
(legacy lifecycle projection). Four terminal/active projector transport cases
and one mixed projection-rebuild case were removed; the real graph API test
now proves completed runs reject pause and cancel with HTTP 409. The other
signal transport and projection tests remain.

The production legacy importer count fell 24 → 23 and the manual import-linter
contract fell 41 → 37 indirect barrel paths. The focused signal, projection,
and graph lifecycle suite passed 64 cases before the new API assertions; the
new API assertion passed separately. The full gate passed 7,258 Python tests
with five skips, 71 graph qualification cases, and 504 UI tests. Pyright
reported zero errors; Ruff, formatting, and API import smoke passed. The
standalone graph qualifier passed eight projection timing and 63 joined cases.

The Wave 6a commit is `7b205e77c`; all hooks passed.

An attempted Wave 6b deletion of `TaskStateProjector` was rolled back before
commit. Focused tests were reduced from 60 task-projection failures to 80
passing retained cases, but the full suite still had 129 failures across
legacy default run creation and task fixtures (7,011 passed, five skipped).
The task projection writer is coupled to the still-live legacy default API
path and many legacy service tests. This exceeded the planned wave scope, so
all Wave 6b code and test edits were restored by exact file paths. The next
slice first makes run creation graph-only and ports its shared API assertions;
the task projector can then be removed alongside the remaining legacy test
fixtures. No graph behavior was deleted in the rolled-back cut.

Wave 6b starts at `7b205e77c` and removes the legacy task-phase HTTP router
and its app/barrel wiring. This retires task detail, start, recovery, retry,
checklist, grade, attempt logs, escalation, approval, and rejection routes;
graph node detail and graph clarification routes remain. A route-table and
HTTP 404 integration test failed before deletion and passed afterward.

Six legacy-only test files were deleted: `test_api_tasks.py`,
`test_api_approval.py`, `test_api_escalation.py`, and
`test_api_full_lifecycle.py` (legacy task route behavior),
`test_api_clarifications.py` (legacy task clarification lifecycle), and
`test_api_task_logs_reparse.py` (legacy attempt-log route helper). Seven
legacy route cases were removed from the mixed activity, agent log, and run
API files, plus one legacy repeat-admission case from
`test_legacy_progression_persistence.py`. The activity feed and SSE
event-type filter tests were ported to graph-created runs; 64 focused retained
API cases passed, and the repeat-progression file passed its eight remaining
cases. The graph activity stream suite remains intact.

The production legacy importer count fell 23 → 22; the manual import-linter
count remained 37 indirect barrel paths. The first full run had one remaining
legacy task-route test (7,209 passed, one failed, five skipped); that case was
removed after classification. The final full gate passed 7,209 Python cases
with five skips, 71 graph qualification cases, and 504 UI tests. Pyright
reported zero errors; Ruff, formatting, and API import smoke passed. The
standalone graph qualifier passed eight projection timing and 63 joined cases.

The Wave 6b commit is `5b34022eb`; all hooks passed.

Wave 6c1 starts at `5b34022eb`. It removes 16 legacy-only test files before
the task-projection writer is retired. Their categories are legacy task
submission and verification (`test_check_and_apply_methods.py`,
`test_auto_verify_workflow.py`, `test_step_auto_verify.py`,
`test_auto_verify_timing.py`, `test_mock_agent_workflow.py`); legacy lifecycle,
completion, and restart (`test_legacy_lifecycle_effect_redelivery.py`,
`test_stopping_state.py`, `test_completion_integration.py`,
`test_full_persistence.py`); legacy fan-out and recovery
(`test_parity_fan_out.py`, `test_parity_recovery.py`,
`test_legacy_progression_persistence.py`); legacy task approval,
clarification, and event replay (`test_approval_workflow.py`,
`test_clarification_workflow.py`, `test_event_sourced_workflow.py`,
`test_clarification_ws_events.py`). Graph lifecycle, finalization, activity,
and broadcast tests remain. No production module changed, so the legacy
importer count stays 22 → 22 and the manual import-linter count stays 37.
The full Python suite passed 7,064 cases with five skips, down from 7,209
passed and five skipped. The full gate also passed 71 graph qualification
cases and 504 UI tests. Pyright, Ruff, and formatting passed. The standalone
qualifier passed eight projection timing and 63 joined cases.

The Wave 6c1 commit is `94f5c17c7`; all hooks passed.

Wave 6c2 starts at `94f5c17c7`. It removes
`db/projections/task_state.py` and its registration in wired event stores,
startup bootstrap, CLI rebuild, and journal restore. Graph runs already use
graph events and the graph-derived API presenter for task state; they create
no legacy task rows. No graph reader or writer imports this projector.

No whole test file was deleted. Seventy-four legacy task-projection cases
were removed from mixed files: 15 direct task projector cases, one registry
dispatch case that required it, 33 legacy `WorkflowService` task cases, 23
legacy command-handler task cases, and two fan-out projection replay cases.
The retained 80 focused run, event, bootstrap, and projection cases passed.
The JSONL bootstrap tests retain event ordering and run/step projection
assertions. Four shared run creation and retired-route API assertions now use
graph responses. Six shared activity and SSE cases now use graph runs and a
real persisted output event for cursor pagination; all 14 activity cases
passed. The graph activity and lifecycle suites remain intact.

The production legacy importer count fell 22 → 21, and the manual
import-linter count fell 37 → 33 indirect barrel paths. The first full run
found six shared activity tests still using legacy task rows (6,984 passed,
six failed, five skipped). After porting them, the full gate passed 6,990
Python tests with five skips, 71 graph qualification cases, and 504 UI tests.
Pyright reported zero errors; Ruff and formatting passed. The standalone
qualifier passed eight projection timing and 63 joined cases.

The Wave 6c2 commit is `ab8804be1`; all hooks passed.

Wave 6d starts at `ab8804be1`. The run API response presenter no longer
imports `workflow.legacy_policy` to calculate actions for historical legacy
runs. It reports no available actions for those retired runs, while graph
actions and required runner input still come from the graph lifecycle view.
No module or test file was deleted. One real API readback case was added for
the historical response, and the graph lifecycle API case passed unchanged.

The production legacy importer count fell 21 → 20. The manual import-linter
count remains 33 indirect barrel paths. The full gate passed 6,991 Python
tests with five skips, 71 graph qualification cases, and 504 UI tests.
Pyright reported zero errors; Ruff and formatting passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6e starts at `4ae0623e8`. API request and background service factories
no longer inject the legacy `LocalAutoVerifyRunner`. The graph review test
job reads routine commands and runs them through its separate `TestRunner`.
No production module or test file was deleted. All 12 slow review test-runner
API cases were ported from legacy start-signal fixtures to graph runs with a
real checkout path; they passed through the same POST/GET review routes.
The adjacent default API suite passed 60 cases. The production legacy
importer count fell 20 → 19, and the manual import-linter count remains 33
indirect barrel paths. The full gate passed 6,991 Python tests with five
skips, 71 graph qualification cases, and 504 UI tests. Pyright reported zero
errors; Ruff and formatting passed. The standalone qualifier passed eight
projection timing and 63 joined cases.

Wave 6f starts at `9a4f8a507`. The SQL projection registry no longer expands
legacy `RunCreated.run_snapshot` or `StepRepeated` payloads into synthetic
step, task, and attempt events. It dispatches and rebuilds only the accepted
event stream. The unused snapshot expansion and its private parsing helpers
were deleted from `workflow/commands/run_lifecycle.py` (208 lines), along with
their barrel exports and checker allow-list entries. The shared run create
and delete commands remain. No test file or test case was deleted. Eighty-nine
focused projection, command, and API cases passed, including the graph run
creation check that confirms zero legacy step and task rows. The production
legacy importer count fell 19 → 18; the manual import-linter count remains
33 indirect barrel paths. The full gate passed 6,991 Python tests with five
skips, 71 graph qualification cases, and 504 UI tests. Pyright reported zero
errors; Ruff and formatting passed. The standalone qualifier passed eight
projection timing and 63 joined cases.

Wave 6g starts at `2f2798ffb`. The clarification API now serves only graph
pending, history, answer, and pending-action routes. The legacy task-side
clarification creation route, legacy service branches, historical pause-reason
helper, unused creation request schema, and corresponding public export were
removed. The architecture route table now reflects the actual GET and POST
routes. One slow test case for the deleted legacy pause-reason helper was
removed; no whole test file was deleted. Sixty-eight graph API and activity
integration cases passed, including the canonical answer and duplicate-answer
conflict path. An API assertion confirms the removed creation route returns
405. The production legacy importer count remains 18 → 18 because the
clarification methods still exist inside `WorkflowService`; the manual
import-linter count remains 33 indirect barrel paths. The full gate passed
6,991 Python tests with five skips, 71 graph qualification cases, and 504 UI
tests. Pyright reported zero errors; Ruff and formatting passed. The standalone
qualifier passed eight projection timing and 63 joined cases.

Wave 6h starts at `3dfc8a1bd`. The graph clarification continuation request
moved from `WorkflowService` to `GraphRunLifecycleService`; the accepted
continuation decision and signal payload now share one helper with the
production graph answer path. The legacy service's task clarification,
answer, readback, and pending-action methods were deleted (550 method lines),
and the evidence-digest API now reads pending actions from the graph lifecycle
service. Three graph continuation call sites and the staged-submission fence
test were ported off the legacy service. No test file or test case was deleted.
Seventeen focused graph continuation and activity cases passed. The production
legacy importer count remains 18 → 18 because other legacy service methods
remain; the manual import-linter count remains 33 indirect barrel paths.

The first full gate passed 6,991 Python tests with five skips but its parallel
joined decision-v1 qualification fixture exceeded the 180-second timeout.
That exact fixture passed alone in 80.77 seconds. The unchanged wave then
passed a full `make test` rerun; after deduplicating the graph continuation
helper, its final full gate passed 6,991 Python tests with five skips, 71 graph
qualification cases, and 504 UI tests. Pyright reported zero errors; Ruff
and formatting passed. The final standalone qualifier passed eight projection
timing and 63 joined cases.

Wave 6i starts at `d6c4fea0d`. The zero-production-caller legacy
`WorkflowService.approve_task`, `reject_task`, and `force_accept_task`
methods were deleted, followed by the now-unreferenced 275-line
`workflow/commands/clarifications.py` command module. Its barrel exports
and transition-checker allow-list entries were removed. Historical event
models remain because event readback still needs their types. No whole test
file was deleted; one synthetic checker case aimed at the deleted command
file was removed as legacy-only. Focused checker and graph API tests passed
536 cases. The production legacy importer count fell 18 → 17; the manual
import-linter count remains 33 indirect barrel paths. The full gate passed
6,990 Python tests with five skips, 71 graph qualification cases, and 504 UI
tests. Pyright reported zero errors; Ruff and formatting passed. The standalone
qualifier passed eight projection timing and 63 joined cases.

Wave 6j starts at `6d558c42e`. The legacy service's checklist update,
requirement escalation, and grade setter methods and their now-unused
requirement-ID helpers were deleted. The 64-line
`workflow/commands/checklist.py` module and its barrel exports were removed.
No whole test file was deleted. One slow durability case was removed as
legacy-only: it explicitly replayed legacy step/task/attempt rows after
legacy start, checklist, submit, and recovery commands. An uncalled legacy
submission-race test helper was also removed. Retained durability, service,
and graph API tests passed 92 cases with slow tests enabled. The production
legacy importer count fell 17 → 16, and the manual import-linter count
remains 33 indirect barrel paths. The full gate passed 6,990 Python tests
with five skips, 71 graph qualification cases, and 504 UI tests. Pyright
reported zero errors; Ruff and formatting passed. The standalone qualifier
passed eight projection timing and 63 joined cases.

Wave 6k starts at `b3c451d89`. The zero-caller legacy recovery completion
methods `complete_recovery_retry`, `complete_recovery_skip`, and
`complete_recovery_abandon` were deleted from `WorkflowService` (251 lines).
`trigger_recovery` remains because legacy submit and verification paths still
call it. No test file or test case was deleted. Sixteen focused workflow and
recovery tests passed. The production legacy importer count remains 16 → 16;
the manual import-linter count remains 33 indirect barrel paths. The full gate
passed 6,990 Python tests with five skips, 71 graph qualification cases, and
504 UI tests. Pyright reported zero errors and Ruff passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6l starts at `3288c4926`. The zero-production-caller legacy
`WorkflowService.execute_script_task`, `check_submission`, `apply_submission`,
`check_verification`, and `apply_verification` methods were deleted (557 lines).
No test file or test case was deleted. Focused workflow, signal-consumer, and
transition-boundary tests passed 497 cases. The production legacy importer
count remains 16 → 16; the manual import-linter contract still reports 33
indirect barrel paths. The first full gate passed 6,990 Python tests with five
skips, but the joined decision-v1 qualification fixture hit its 180-second
guard under parallel load. The exact public qualification case passed alone
in 80.52 seconds. The unchanged full gate rerun passed 6,990 Python tests
with five skips, 71 graph qualification cases, and 504 UI tests. Pyright
reported zero errors and Ruff passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6m starts at `2a712a77d`. The legacy submit, step auto-verify,
verification, and recovery-trigger methods were deleted from `WorkflowService`,
along with their unused imports and working-path helper. The test-only signal
drain helper no longer dispatches retired activity signals. The six slow cases
in `tests/unit/test_worktree_commit_events.py` were classified as legacy-only
and the file was deleted: each drives `WorkflowService.submit_for_verification`
and its legacy attempt/worktree auto-commit contract. Graph worktree ownership,
accepted-tree finalization, and cancellation have separate retained integration
coverage in `test_graph_run_driver.py`, `test_graph_file_state_boundary.py`, and
`test_graph_runner_recovery_dispatch.py`. Thirty-four focused API, signal,
lifecycle, and recovery cases passed. The production legacy importer count fell
16 → 15; the manual import-linter count remains 33 indirect barrel paths. The
full gate passed 6,990 Python tests with five skips, 71 graph qualification
cases, and 504 UI tests. Pyright reported zero errors and Ruff passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6n starts at `20ac6fabd`. The legacy fan-out service executor,
`start_task`, and orphaned private fan-out/delegation helpers were removed from
`WorkflowService` (1,058 source lines). The unused fan-out policy and
auto-verify runner constructor hooks were removed; three test fixtures stopped
passing the unused auto-verify argument. No test file or assertion was deleted.
Thirty-four focused scaffolding, worktree, workflow, and signal cases passed.
The production legacy importer count fell 15 → 10, and the manual
import-linter count remains 33 indirect barrel paths. The full gate passed
6,990 Python tests with five skips, 71 graph qualification cases, and 504 UI
tests. Pyright reported zero errors and Ruff passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6o starts at `6f3805bd7`. The zero-production-caller legacy
`WorkflowService.recover_run` path, its private branch checkout and task lookup
helpers, zero-caller legacy rearm wrappers, and `RecoveryResult` type were
deleted. The two `test_workflow_recovery_statuses.py` cases were classified as
legacy-only because they invoke only the retired task recovery method; the
file was deleted. Graph recovery behavior remains covered by the retained
`test_graph_runner_recovery_dispatch.py` suite. Sixteen focused workflow,
backward-route, and graph recovery cases passed. The production legacy
importer count remains 10 → 10; the manual import-linter count remains 33
indirect barrel paths. The full gate passed 6,988 Python tests with five
skips, 71 graph qualification cases, and 504 UI tests. Pyright reported zero
errors and Ruff passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6p starts at `cb901e7ba`. The legacy `transition-back` API route,
request schema, service rewind method, UI client/hook, and both dashboard
Revert controls were deleted. Graph-derived step and task progress display
remains. Before the edit, the API retirement case observed 409 and the UI case
found a Revert button; after the edit, the route returns 404 and completed
steps display without the unsupported action. Two legacy API route cases, two
request validation cases, one legacy service rewind race case, and four UI
Revert/action-menu cases were removed or replaced with route and display
acceptance assertions. No whole test file was deleted. Focused checks passed
55 Python and 57 UI cases. The production legacy importer count fell 10 → 9;
the manual import-linter count remains 33 indirect barrel paths. The first
full gate passed 6,984 Python tests with five skips and 71 graph qualification
cases, then exposed two obsolete RunCard menu expectations. After replacing
those assertions, the full gate passed 6,984 Python tests with five skips, 71
graph qualification cases, and 502 UI tests. Pyright reported zero errors;
Ruff, UI lint, and UI type checking passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6q starts at `09c393895`. The joined decision-v1 graph driver now
enqueues start and cancellation through `GraphRunLifecycleService` instead of
the graph branches of `WorkflowService`. The exact joined public qualification
case passed in 79.83 seconds, including its cancellation/restart scenario.
No test or production file was deleted. The production legacy importer count
remains 9 → 9, and the manual import-linter count remains 33 indirect barrel
paths. The full gate passed 6,984 Python tests with five skips, 71 graph
qualification cases, and 502 UI tests. Pyright reported zero errors and Ruff
passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6r starts at `f40edf347`. Zero-production-caller legacy completion,
manual-skip continuation, runtime observation, and no-task consequence methods
were removed from `WorkflowService`, with their now-unused helper and two
calls to the retired no-op parent-control hook (194 service lines). One
integration case for `apply_complete_run` after a competing legacy step rewind
was classified as legacy-only and removed. Graph lifecycle completion checks
and the boundary checker remain. Twenty-four focused workflow and boundary
cases passed. The production legacy importer count remains 9 → 9; the manual
import-linter count remains 33 indirect barrel paths. The full gate passed
6,983 Python tests with five skips, 71 graph qualification cases, and 502 UI
tests. Pyright reported zero errors and Ruff passed.
The standalone qualifier passed eight projection timing and 63 joined cases.

Wave 6s starts at `2ece5bdad`. `SignalConsumer` now requests graph driver
crash and liveness pauses through an injected `GraphRunLifecycleService`
factory. The factory defaults to the real graph service built from the current
session. Five focused crash-pause cases initially failed because their
scripted failures were attached to the retired `WorkflowService` factory; they
were moved to real graph-service subclasses and still prove fresh-session
retry, bounded exhaustion, and cancellation propagation. All 36 focused
liveness and start-routing cases passed after the change. No test case or file
was deleted. The production legacy importer count remains 9 → 9; the manual
import-linter count remains 33 indirect barrel paths. The full gate passed
6,983 Python tests with five skips, 71 graph qualification cases, and 502 UI
tests. Pyright reported zero errors and Ruff passed.
The first standalone qualifier run hit the joined fixture timing guard under
parallel workers. Its affected decision-v1 case passed alone in 78.05
seconds, and the unchanged standalone rerun passed eight projection timing
and 63 joined cases.

Wave 6t starts at `8c598c775`. The `workflow/delegation/` package had no
production caller beyond the workflow export barrel, so its six files and
exports were deleted. The package-owned delegation boundary script had no
remaining state owner and was deleted with its test. Three test files (28
cases: `test_delegation_boundaries.py`, `test_delegation_fan_out.py`, and
`test_delegation_models.py`) were classified as legacy-only delegation and
fan-out behavior. No graph test was deleted or ported. The architecture map,
dependency inventory, and manual import-linter contract were updated for the
removed module. The production legacy importer count remains 9 → 9; the
manual import-linter violation count fell 33 → 29. The API import smoke and
11 focused graph parent/child and transition cases passed. The full gate
passed 6,955 Python tests with five skips, 71 graph qualification cases, and
502 UI tests; pyright reported zero errors and Ruff passed. The standalone
qualifier passed eight projection timing and 63 joined cases.

Wave 6u starts at `dd4b50c40`. `workflow/agent/auto_verify.py` had no
production caller after the legacy executor removal. Its public exports and
architecture-map entry were removed. Two dedicated test files (17 cases:
`test_auto_verify.py` and `test_auto_verify_runner.py`) were classified as
legacy auto-verify behavior and deleted. No graph test was deleted or ported.
The production legacy importer count remains 9 → 9; the manual import-linter
violation count remains 29. The API import smoke passed. The full gate passed
6,938 Python tests with five skips, 71 graph qualification cases, and 502 UI
tests; pyright reported zero errors and Ruff passed. The first standalone
qualifier hit the joined fixture timing guard under parallel workers. The
affected decision-v1 case passed alone in 77.46 seconds. A second default
run and a four-worker run cancelled the same shared fixture under the
180-second pytest timeout. The unchanged standalone suite passed with one
outer pytest worker: eight projection timing and 63 joined cases.

Wave 6v starts at `27b0ca3dc`. `workflow/agent/context_builder.py` and
`summary_cache.py` had no production callers. Their barrel exports, the
unused `api.deps.get_summary_caches` accessor, and the app-state cache entry
were removed. Two dedicated unit files (56 cases: `test_context_builder.py`
and `test_summary_cache.py`) were classified as legacy task-context behavior
and deleted. No graph test was deleted or ported. Twenty-five focused graph
prompt and template tests passed. The production legacy importer count remains
9 → 9, and the manual import-linter violation count remains 29. The API
import smoke passed. The full gate passed 6,882 Python tests with five skips,
71 graph qualification cases, and 502 UI tests; pyright reported zero errors
and Ruff passed. The first standalone qualifier cancelled its shared
decision-v1 outcome future; an unchanged rerun with one outer pytest worker
passed eight projection timing and 63 joined cases.

Wave 6w starts at `96ef4a36b`. The remaining `workflow/agent/` prompt and
template modules had no production callers. Their three files and barrel
exports were deleted; shared clarification exports now come directly from
`workflow.clarifications`. Two dedicated template test files (36 cases:
`test_templates.py` and `test_template_resolution.py`) and 59 legacy prompt
cases in `test_prompt_generation.py` were classified as legacy-only behavior
and removed. The other 22 tests in that mixed file were retained with a
representative active-runner prompt input and still check CLI, OpenHands, and
Codex Server prompt behavior. Forty-three focused runner and graph prompt
cases passed. The production legacy importer count remains 9 → 9; manual
import-linter violations fell 29 → 25. The first full gate reached an
intermittent joined decision-v1 fixture cancellation after the Python suite
passed. Disposable graph event journals showed that blocked cases had
already accepted a `graph_blocked` pause before the signal consumer quiesced
their driver. The joined fixture now accepts that cancellation only for the
three blocked cases when graph lifecycle readback confirms the durable
`graph_blocked` pause. Unexpected cancellations still raise. The isolated
decision-v1 case, the final full gate (6,787 Python tests, five skips, 71
graph qualification cases, 502 UI tests), pyright, Ruff, and the standalone
qualifier (eight projection timing and 63 joined cases) passed.

Wave 6x starts at `c19d1aa14`. The graph-shared run creation/deletion command
module moved from `workflow/commands/run_lifecycle.py` to
`workflow/run_lifecycle.py` without changing its handlers or tests. Its
existing transition-ownership and historical codemod path entries were
relocated with it; no new checker exemption was added. No test file or case
was deleted or ported. Sixty-two focused command, workflow, and graph
readback cases passed. The production legacy importer count fell 9 → 8;
manual import-linter violations remain 25. The first standalone qualifier
exposed a remaining race in the joined fixture: a graph-blocked pause had
been accepted, but the public lifecycle had not yet become `paused` when
the driver was quiesced. The fixture now waits up to five seconds for the
durable `graph_blocked` pause and still fails for unrelated cancellation
or a missing pause. The isolated decision-v1 case, the final full gate
(6,787 Python tests, five skips, 71 graph qualification cases, 502 UI
tests), pyright, Ruff, transition-ownership checker, and standalone qualifier
(eight projection timing and 63 joined cases) passed.

Wave 6y starts at `98ff13f49`. Eleven graph integration-test start calls and
the deterministic graph recovery smoke moved from `WorkflowService.start_run`
to `GraphRunLifecycleService.start_run`. The graph branch of the legacy
service method now rejects graph starts; a new integration counterexample
proves the rejection leaves the graph start action available. No test file
or case was deleted. The first full gate exposed the deterministic smoke's
remaining legacy start call; its exact case passed after that call was
ported. Fifty focused graph lifecycle and liveness cases passed. The
production legacy importer count remains 8 → 8; manual import-linter
violations remain 25. The final full gate passed 6,788 Python tests with
five skips, 71 graph qualification cases, and 502 UI tests. Pyright, Ruff,
and the standalone qualifier (eight projection timing and 63 joined cases)
passed.

Wave 6z starts at `4dad5aa6c`. Twenty-eight graph pause, resume, and cancel
calls across four integration-test files moved from `WorkflowService` to
`GraphRunLifecycleService`. The legacy service's graph branches for those
three methods now reject graph requests. A new integration counterexample
checks that the legacy service cannot enqueue these requests while graph
lifecycle readback still offers the actions, and confirms the graph service
can pause the run. No test file or case was deleted. The production legacy
importer count remains 8 → 8 and manual import-linter violations remain 25.
Sixty-seven focused graph lifecycle and routing cases passed. The full gate
passed 6,789 Python tests with five skips, 71 graph qualification cases, and
502 UI tests. Pyright reported zero errors, Ruff passed, and the standalone
qualifier passed eight projection timing and 63 joined cases.

Wave 6aa starts at `37c83d4ae`. Zero-caller `WorkflowService` child pause and
cancel helpers, historical child listing, no-op oversight wrappers, the
retired oversight-parent predicate, and the legacy-only terminal waiter were
deleted. The uncalled `RunRepository.list_child_runs` query was deleted with
its sole service caller. Shared run reads now return repository results
directly. The transition-ownership review no longer describes the removed
child helpers. No test file or case was deleted or ported. Forty-three focused
service and graph readback cases passed. The production legacy importer count
remains 8 → 8 and manual import-linter violations remain 25. The full gate
passed 6,789 Python tests with five skips, 71 graph qualification cases, and
502 UI tests. Pyright reported zero errors, Ruff passed, and the standalone
qualifier passed eight projection timing and 63 joined cases.

Wave 6ab starts at `2bb0c420b`. The graph runner-selection event writer moved
from `WorkflowService.apply_graph_runner_selection` to
`GraphRunLifecycleService`. The signal consumer now calls the graph service
before resume acceptance and driver arming. The app's graph-service factory
attaches the existing WebSocket event broadcast listener to preserve the
`agent_changed` notification. A test-first integration case failed before
the new graph method existed; it now verifies the persisted runner metadata,
one event, one notification, and duplicate no-op behavior. No test file or
case was deleted or ported. Three focused runner-selection and resume cases
passed. The production legacy importer count remains 8 → 8 and the manual
import-linter violation count remains 25. The first full gate passed 6,790
Python tests with five skips, then the parallel graph qualifier timed out in
the shared joined fixture and four separate cases. Those four cases passed
in isolation, and the unchanged standalone qualifier passed all 71 cases.
The full gate rerun passed 6,790 Python tests with five skips, 71 graph
qualification cases, and 502 UI tests. Pyright reported zero errors and Ruff
passed.

Wave 6ac starts at `29d910a8e`. The retired
`GET /api/runs/{id}/evidence` route, its `run.evidence.v1` response schemas,
public API exports, and empty `WorkflowService` evidence collector were
deleted. The route had no UI caller and always returned an empty collection;
the graph evidence digest remains available. A test-first graph API case
observed HTTP 200 from the retired route before deletion, then HTTP 404 after
deletion while `/evidence-digest` still returned 200. The architecture route
table was updated. No test file or case was deleted or ported. The production
legacy importer count remains 8 → 8 and manual import-linter violations
remain 25. The full gate passed 6,791 Python tests with five skips, 71 graph
qualification cases, and 502 UI tests. Pyright reported zero errors, Ruff
passed, and the standalone qualifier passed eight projection timing and 63
joined cases.

Wave 6ad starts at `b8a3199e2`. The zero-production-caller
`WorkflowService.wait_for_run_lifecycle`, its private readback model, and the
legacy-only `get_task` method were deleted. The graph test for a historical
active compatibility row was ported from the service long poll to the public
`GET /api/runs/{id}` response, retaining its blocked status and missing-history
error assertions. The sole legacy task getter test in
`test_workflow_service.py` was deleted as legacy-only behavior; no graph test
was deleted. Forty-four focused service and graph cases passed. The
production legacy importer count remains 8 → 8 and manual import-linter
violations remain 25. The full gate passed 6,790 Python tests with five skips,
71 graph qualification cases, and 502 UI tests. Pyright reported zero errors,
Ruff passed, and the standalone qualifier passed eight projection timing and
63 joined cases.

Wave 7a starts at `a5225003f`. The run-create API now accepts the existing
`execution_mode` request field but always creates a graph run and validates
the routine as a graph. This includes requests carrying `"legacy"`, as the
current create form can still send that value; the response reports `"graph"`.
The graph budget check no longer rejects such a request, and creation always
returns graph-derived response data. A changed API acceptance case failed on
the old legacy result before the code change, then passed with graph result.
Five shared tests were ported: legacy-field create, graph budget with that
field, retired-runner start guard, run-created event shape, and activity event
shape. Seven legacy-only cases were removed: four in `test_api_runs.py`
(historical legacy actions, two legacy signal-drain starts, startup-orphan
deletion), two in `test_codex_lifecycle.py` (legacy signal-drain start and
local recovery), and the sole test in `test_signal_queue.py` (legacy signal
application); the last file and its local fixtures were deleted. Existing
graph start and duplicate-start integration cases remain. The production
legacy importer count remains 8 → 8 and manual import-linter violations
remain 25. The full gate passed 6,783 Python tests with five skips, 71 graph
qualification cases, and 502 UI tests. Pyright reported zero errors, Ruff
passed, and the standalone qualifier passed eight projection timing and 63
joined cases. Existing historical legacy runs and the legacy start branch
remain for later deletion; no live database was changed.

Wave 7b starts at `aebd214c6`. The REST start route now calls only
`GraphRunLifecycleService`; a historical legacy run receives HTTP 409 without
an enqueued start signal. The graph service explicitly fences non-graph runs.
`WorkflowService.start_run`, `apply_start_run`, initial step progression, and
their now-unused engine, session-state, task-payload and persistence helpers
were deleted. The integration signal-drain helper rejects a graph start rather
than applying the removed legacy method. One legacy-only test of starting a
run across service instances was deleted. The prior service-level graph-start
rejection case was ported to a REST boundary case for a historical legacy run;
the graph startup recovery test retained its graph and stale-row assertions
while dropping the obsolete legacy-start setup. No test file was deleted.
The production legacy importer count fell 8 → 5; manual import-linter
violations remain 25. One hundred focused integration cases passed with three
deselected. The full gate passed 6,782 Python tests with five skips, 71 graph
qualification cases, and 502 UI tests. Pyright reported zero errors, Ruff
passed, and the standalone qualifier passed eight projection timing and 63
joined cases. The remaining five legacy imports are all in `WorkflowService`.

Wave 7c starts at `04dd25234`. `GraphRunLifecycleService` now fences
historical non-graph rows for pause, cancel, and resume, matching its start
guard. An integration counterexample changed the compatibility mode on a run
with canonical graph history; before the guard, a pause signal was accepted.
`WorkflowService`'s zero-production-caller legacy pause, cancel, and resume
request methods, its stop request helper, and its private signal-queue factory
were deleted. The graph clarification tests now construct a real event-backed
signal queue directly, rather than reaching through that private helper. One
graph lifecycle integration case was ported from asserting legacy-service
rejection to asserting graph-service rejection of mislabeled rows. No test
case or file was deleted. The production legacy importer count remains 5 → 5
and manual import-linter violations remain 25. The first full gate found five
graph qualification tests using the private queue factory; all nine tests in
that module passed after the test repair. The full gate rerun passed 6,782
Python tests with five skips, 71 graph qualification cases, and 502 UI tests.
Pyright reported zero errors, Ruff passed, and the standalone qualifier
passed eight projection timing and 63 joined cases.

Wave 7d starts at `7cf1f17a5`. The legacy `WorkflowService.apply_cancel_run`
path and its terminal effect reservation, environment teardown, and worktree
deletion helpers were deleted. Its sole production use of
`workflow/completion.py` disappeared, so that module, its public export, and
its stale architecture/import-contract entries were removed. The integration
signal helper now rejects a cancel signal instead of invoking the retired
legacy application method. Seven unit cases in the deleted
`test_completion_actions.py` file were removed as legacy executor cleanup;
two slow cases in `test_cli.py` were removed as legacy-only lifecycle tests.
No graph test was deleted or ported. Shared graph worktree finalization remains
owned by graph code. The production legacy importer count fell 5 → 4, and
manual import-linter violations fell 25 → 21. Ninety-one focused default
cases and all 16 remaining slow CLI cases passed. The full gate passed 6,775
Python tests with five skips, 71 graph qualification cases, and 502 UI tests.
Pyright reported zero errors, Ruff passed, and the standalone qualifier
passed eight projection timing and 63 joined cases. No live database changed.


Wave 7e starts at `b259cfeb2`. The legacy `WorkflowService.apply_pause_run`
and `apply_resume_run` methods, their private attempt/reset and runner-config
helpers, and the legacy writer and pause-position queries were deleted. The
integration signal helper now requires `SignalConsumer` for every lifecycle
signal instead of calling those removed methods. Graph start and resume in
`SignalConsumer` import runner validation from its owning workflow module,
removing an incidental dependency on the legacy service file. No test case or
file was deleted or ported. The now-orphaned legacy attempt/fan-out command
module and its tests are retained for separate classification and deletion.
The production legacy importer count fell 4 → 3; manual import-linter
violations remain 21. Sixty-seven focused cases passed. The full gate passed
6,775 Python tests with five skips, 71 graph qualification cases, and 502 UI
tests. Pyright reported zero errors, Ruff passed, and the standalone qualifier
passed eight projection timing and 63 joined cases. No live database changed.

Wave 7f starts at `9543e22a5`. `WorkflowService` no longer appends a legacy
lifecycle action after worktree setup failure; the graph worktree failure
record remains, and a historical legacy run is rejected before any failure
event is written. The unused `fail_worktree_reset`, legacy action writer,
decision-buffer adapter, legacy facts builder, and graph-mode predicate were
deleted. A new integration counterexample failed before the change because a
legacy row accepted the failure action; it now passes while the existing graph
preparation failure case remains green. No test case or file was deleted or
ported. The production legacy importer count fell 3 → 0; manual
import-linter violations remain 21. The full gate passed 6,776 Python tests
with five skips, 71 graph qualification cases, and 502 UI tests. Pyright
reported zero errors, Ruff passed, and the standalone qualifier passed eight
projection timing and 63 joined cases. Legacy modules are now orphaned from
production and remain for subsequent file/test deletion. No live database
changed.

Wave 7g starts at `d475e928e`. The orphaned
`workflow/commands/attempt_and_fanout.py` module, its command and handler
barrel exports, and its obsolete transition checker and vocabulary-codemod
owner entries were deleted. Seven cases at the end of
`test_command_handlers.py` were deleted as legacy task attempt, parent
oversight, and fan-out behavior; shared run creation, worktree commands, and
historical event replay cases in that file remain. No graph test was deleted
or ported. The production legacy importer count remains 0 → 0 and manual
import-linter violations remain 21. Four hundred eighty-nine focused command
and boundary checker cases passed. The full gate passed 6,769 Python tests
with five skips, 71 graph qualification cases, and 502 UI tests. Pyright
reported zero errors, Ruff passed, and the standalone qualifier passed eight
projection timing and 63 joined cases. No live database changed.


Wave 7h starts at `72f558f7a`. The orphaned legacy command modules
`workflow/commands/status_mutations.py`, `step_gates.py`, and
`task_run_admission.py` were deleted with their barrel exports. The transition
ownership checker no longer grants these removed producers and writers special
ownership or applies their obsolete proof rules. Four cases in
`test_command_handlers.py` and the ten cases in the deleted
`test_step_human_approval_policy.py` were removed as legacy run action,
fan-out, completion, and human step gate behavior. Six checker cases tied to
the deleted owner files were removed; generic boundary checks remain. Shared
run/worktree command and historical event replay tests remain; no graph test
was deleted or ported. The production legacy importer count remains 0 → 0 and
manual import-linter violations remain 21. The focused command and boundary
suite passed 479 cases. The full gate passed 6,749 Python tests with five
skips, 71 graph qualification cases, and 502 UI tests. Pyright reported zero
errors, Ruff passed, and the standalone qualifier passed eight projection
timing and 63 joined cases. No live database changed.

Wave 7i starts at `19330a806`. The orphaned
`workflow/artifacts/{conditions,models,registry}.py` package and its public
exports were deleted. The package had no production callers; the sole test
file, `test_artifact_registry.py`, contained 15 cases for its old in-memory
registry and was removed as legacy-only behavior. No shared or graph test was
deleted or ported. The obsolete artifact package entries were removed from
the dependency inventory and import-linter deny list, and the architecture
and agent guidance now describe historical condition replay without naming
the deleted observer. The production legacy importer count remains 0 → 0;
manual import-linter violations fell 21 → 17. Import smoke passed. The full
gate passed 6,734 Python tests with five skips, 71 graph qualification cases,
and 502 UI tests. Pyright reported zero errors, Ruff passed, and the
standalone qualifier passed eight projection timing and 63 joined cases. No
live database changed.

Wave 7j starts at `da7c40151`. The uncalled `WorkflowEngine` implementation
in `workflow/engine/engine.py` and its public exports were deleted. Four whole
test files for that retired state machine were removed as legacy executor and
lifecycle behavior: `test_workflow_engine.py`, `test_escalation.py`,
`test_stopping_state.py`, and `test_workflow_execution.py`. Engine-only sections
were removed from `test_locks.py` and `test_backward_transitions.py`; their
shared lock-manager tests and pure transition-tracker/decision tests remain.
`test_task_transitions.py` now injects the existing deterministic test clock
instead of constructing the deleted engine clock. One checker test that read
the deleted source file was removed. No graph test was deleted. The production
legacy importer count remains 0 → 0 and manual import-linter violations remain
17. The first full gate found that obsolete source-inspection test; the focused
boundary suite passed 468 cases after removing it. The full gate rerun passed
6,683 Python tests with five skips, 71 graph qualification cases, and 502 UI
tests. Pyright reported zero errors, Ruff passed, and the standalone qualifier
passed eight projection timing and 63 joined cases. No live database changed.

Wave 7k starts at `f26b8d73d`. The uncalled `state/session.py`
`SessionStateManager` and the now-empty `workflow/commands` wrapper package
were deleted. The workflow public barrel imports shared creation and worktree
commands directly from `run_lifecycle.py` and `worktree_commands.py`; their
public names remain available. `test_session_state.py` (ten cases) and
`test_session_persistence.py` (six cases) were removed as legacy in-memory
session behavior. No graph or shared command tests were deleted or ported.
The two deleted module entries were removed from the dependency inventory and
import-linter deny list. The production legacy importer count remains 0 → 0;
manual import-linter violations fell 17 → 8. Import smoke passed. The full
gate passed 6,667 Python tests with five skips, 71 graph qualification cases,
and 502 UI tests. Pyright reported zero errors, Ruff passed, and the
standalone qualifier passed eight projection timing and 63 joined cases. No
live database changed.

Wave 7l starts at `d3e9b914a`. The remaining legacy
`workflow/engine/{condition_evaluator,errors,gates,grades,transitions}.py`
package and `workflow/legacy_policy.py` were deleted. Shared workflow errors
now export directly from `workflow/errors.py`. The transition ownership checker
lost the retired policy-copy and event-factory exceptions while retaining its
producer/writer rules and the retired-adapter reintroduction check.

Seventeen deleted test files had the single reason category **legacy-only
behavior**: `test_repeat_for_edge_cases.py`, `test_checklist_gates.py`,
`test_condition_evaluator.py`, `test_grade_evaluation.py`,
`test_human_gates.py`, `test_human_interaction_transitions.py`,
`test_legacy_progression_facts.py`, `test_legacy_recover_to_task_decision.py`,
`test_legacy_step_decisions.py`, `test_legacy_task_decisions.py`,
`test_legacy_task_run_admission.py`, `test_legacy_transition_policy.py`,
`test_repeat_for_expansion.py`, `test_revert_task_to_phase_start.py`,
`test_task_transitions.py`, `test_transitions_fan_out.py`, and
`test_transitions_recovering_force_accept.py`. Their
`tests/legacy_decision_helpers.py` support file was also deleted. The legacy
sections of `test_conditional_steps.py` were removed while its three graph API
cases remain; six shared transition-tracker model cases remain in
`test_backward_transitions.py`; the shared config cases remain in
`test_config_models.py`. Four checker cases tied to the deleted policy owner
were removed. No graph test was deleted or ported.

The production legacy importer count remains 0 → 0 and manual import-linter
violations fell 8 → 0; the import-linter contract is kept. Focused retained
coverage passed 505 unit and three graph API cases. The full gate passed 6,266
Python tests with five skips, 71 graph qualification cases, and 502 UI tests,
401 fewer Python cases than the preceding wave. Pyright reported zero errors,
Ruff passed, and the standalone qualifier passed eight projection timing and
63 joined cases. No live database changed.

Wave 7m starts at `4a789f8b3`. CLI run creation now offers only the graph
carrier and always validates the routine for graph execution. Its retired
`--execution-mode legacy` option is rejected; the integration counterexample
failed before the change and passed afterward. The unused execution-mode
precedence resolver and its one legacy-only test were deleted. Global config
normalizes a historical `default_execution_mode: legacy` value to `graph`,
and the API request schema normalizes its compatibility `execution_mode` input
to `graph`; the API continues accepting the UI's current field while run
creation ignores it. The five opt-in slow default-carrier tests passed after
two obsolete legacy-mode assertions were ported to graph readback and one
graph-derived task-status assertion was corrected from pending to completed.
No graph test was deleted. The production legacy importer count and manual
import-linter violations remain 0 → 0. The full gate passed 6,265 Python
tests with five skips, 71 graph qualification cases, and 502 UI tests.
Pyright reported zero errors, Ruff passed, and the standalone qualifier passed
eight projection timing and 63 joined cases. No live database changed.

Wave 7n starts at `1077bba44`. Shared run creation now emits only a graph
`RunCreated` event. The initial legacy step, task, and attempt event fanout,
its command snapshot models, and the zero-caller `CreateTaskCommand` handler
were deleted from `workflow/run_lifecycle.py`; there were no module moves.
Four shared tests were ported: one run creation test now asserts graph
metadata and no step/task rows even when handed a legacy-shaped `Run`, and
three historical-row integration fixtures now mark test-only rows as legacy
after creation so their protective boundary and retention assertions remain.
No test file or graph test was deleted. The counterexample failed before the
implementation and passed afterward. The production legacy importer count
and manual import-linter violations remain 0 → 0. Import smoke passed. The
full gate passed 6,265 Python tests with five skips, 71 graph qualification
cases, and 502 UI tests. Pyright reported zero errors, Ruff passed, and the
standalone qualifier passed eight projection timing and 63 joined cases. No
live database changed.

Data cleanup preparation starts at `3a1f14b8f` while Wave 7 mode-branch
collapse continues. The one-time `scripts/cleanup_legacy_run_data.py` command
defaults to a read-only dry run and requires port 8000 to be stopped before
`--apply`. Its apply path creates a timestamped SQLite backup, verifies the
backup, rechecks the service and inventory, and deletes only database records;
it does not touch git branches or worktrees. It refuses to delete progressed
graph step/task data or runs with retained child references. Two disposable
database tests cover deletion and refusal. The live dry run found 58 legacy
runs, 12,037 workflow events, 73 legacy steps, 105 legacy tasks, 114 attempts,
108 costs and interactions, two clarification requests and responses, plus
241 graph steps and 94 graph tasks that never progressed. No live database
changed. The first full gate timed out in an unrelated graph submission
process-group cancellation case; that case passed in isolation, and the full
gate rerun passed 6,267 Python tests with five skips, 71 graph qualification
cases, and 502 UI tests. Pyright reported zero errors, Ruff passed, and the
standalone qualifier passed eight projection timing and 63 joined cases.
The production legacy importer count and manual import-linter violations
remain 0 → 0. No test file was deleted; two integration cases were added.

Wave 7o starts at `f64f642a9`. The run API list and detail routes now always
read graph lifecycle status and graph-derived step/task summaries. The legacy
step/task response assembly, historical mode branches in lifecycle and merge
routes, and the legacy startup-orphan deletion exception were removed. The
evidence digest and run response schemas report the graph carrier. One
graph-qualification integration case was expanded to give a completed graph
run a stale `legacy` row marker and verify detail, list, and digest readback;
it failed as `draft` before the change and passed afterward. No test was
deleted or moved. The production legacy importer count and manual
import-linter violations remain 0 → 0. Import smoke passed. The full gate
passed 6,267 Python tests with five skips, 71 graph qualification cases, and
502 UI tests. Pyright reported zero errors, Ruff passed, and the standalone
qualifier passed eight projection timing and 63 joined cases. No live
database changed.

Wave 7p starts at `bb61300d4`. Graph lifecycle acceptance, signal delivery,
driver execution and quiescence, finalization, worktree preparation failure,
and graph conflict-resolution jobs no longer branch on the compatibility
`execution_mode` row. Two historical legacy-row-only integration cases were
deleted: start-route refusal and worktree-preparation refusal. Shared signal
JSONL export coverage was ported to a retired signal, while its graph signal
fixtures no longer set a mode. Graph integration cases now pin pause/cancel,
complete driver/finalizer execution, failed preparation, API readback, and
the graph-native conflict job with a stale row marker. The counterexamples
failed before the relevant guard removals and passed afterward. No graph test
was deleted. The production legacy importer count and manual import-linter
violations remain 0 → 0. Import smoke passed. The full gate passed 6,265
Python tests with five skips, 71 graph qualification cases, and 502 UI tests.
Pyright reported zero errors, Ruff passed, and the standalone qualifier
passed eight projection timing and 63 joined cases. No live database changed.

Wave 7q starts at `5e1b165c9`. Startup worktree retention now expires only
completed graph runs with a durable finalization receipt and preserves
worktrees whose run row has been removed, as D10 requires. Startup graph
recovery, CLI listing/start/approval, graph liveness enumeration, and graph
cost rollup no longer inspect the row's execution mode. Routine config
normalizes historical `execution_mode: legacy` declarations to graph. The
graph lifecycle boundary checker now requires a lifecycle view and forbids
compatibility-row terminal status in retention; it no longer requires an
execution-mode branch. Two legacy-only activity-stream cases were deleted;
the shared graph output tests remain. The new routine and checker cases and
ported retention, CLI, liveness, and cost cases each pinned the relevant
failure before the fix. The first full gate caught the checker’s obsolete
branch requirement; the focused checker passed after updating its rule. The
full gate rerun passed 6,267 Python tests with five skips, 71 graph
qualification cases, and 502 UI tests. Pyright reported zero errors, Ruff
passed, and the standalone qualifier passed eight projection timing and 63
joined cases. The production legacy importer count and manual import-linter
violations remain 0 → 0. No live database changed.

Wave 8a starts at `dfa9b151a`. `CostRecordModel` and
`InteractionLogArtifactModel` were removed from ORM metadata and public
exports. The retired `scripts/cost_report.py`, which queried only the legacy
cost table, was deleted. The one-time cleanup command now drops both tables
inside its guarded transaction, after verifying that no graph rows exist;
its inventory also accepts a fresh database where those tables are absent.
One new integration test verifies a fresh database has neither table, and
the cleanup integration test creates historical versions of both to prove
their removal. No production module was moved, no test was deleted, and no
test was ported. The production legacy importer count and manual
import-linter violations remain 0 → 0. Pyright, Ruff, and import smoke passed.
The full gate passed 6,268 Python tests with five skips, 71 graph
qualification cases, and 502 UI tests. The standalone qualifier passed eight
projection timing and 63 joined cases. No live database changed.

Wave 8b starts at `7e8f9e827`. `RunStateProjector` no longer writes legacy
step rows or advances the legacy step index from step events. The event
definitions remain as historical decoders; no module moved. Fifteen
legacy-only test cases were deleted: step creation, completion, skip,
approval, repeat/rewind/advance projections and legacy JSONL bootstrap.
One shared restore-script test was ported from legacy history JSONL to
canonical event JSONL, and the run deletion test now checks its surviving
run-row contract. The counterexamples failed as expected before retiring
their tests. Production legacy importers and manual import-linter violations
remain 0 → 0. Import smoke, Pyright and Ruff passed. The full gate passed
6,253 Python tests with five skips, 71 graph qualification cases, and 502 UI
tests. The standalone qualifier passed eight projection timing and 63 joined
cases. No live database changed.

Wave 8c starts at `7cb5c92a8`. `RunRepository` no longer eagerly loads or
materializes legacy step/task/attempt rows into graph `Run` values; run token
metrics now come only from run-level usage facts. Two zero-caller task-row
repository readers were removed. The stale-row counterexample failed before
the change and passed afterward in both repository test locations. Four
legacy-only test cases were deleted: one task-verification field round trip
and three attempt-output/error row round trips. Shared run metadata, usage,
resave, routine references, and two agent event-store cases were ported to
run-level graph fixtures. No module moved and no graph test was deleted.
Production legacy importers and manual import-linter violations remain
0 → 0. Import smoke, Pyright and Ruff passed. The full gate passed 6,249
Python tests with five skips, 71 graph qualification cases, and 502 UI tests.
The standalone qualifier passed eight projection timing and 63 joined cases.
The test-only `save_run` helper still
writes nested rows; the next schema wave removes that writer and its ORM
metadata. No live database changed.

Wave 8d starts at `9ee119e6d`. The compatibility `save_run` path now writes
only run metadata; `run_to_model` no longer builds step, task, or attempt
models. The zero-production-caller `update_latest_attempt` mutation and its
public export were deleted. The five attempt-specific aggregation tests and
one positive public-export case were deleted; two absent-export cases were
added. Four pure usage-merge tests and the shared graph usage sink remain.
The save-run integration counterexample showed a stale step row before the
change and zero rows afterward. No module moved and no graph test was
deleted. Production legacy importers and manual import-linter violations
remain 0 → 0. Import smoke, Pyright and Ruff passed. The full gate passed
6,245 Python tests with five skips, 71 graph qualification cases, and 502 UI
tests. The standalone qualifier passed eight projection timing and 63 joined
cases. No live database changed.

Wave 8e starts at `d819438d3`. Eight graph acceptance fixtures now build a
run carrier without phantom legacy step/task rows. The run API integration
case still proves graph-derived `steps[].tasks[]` in both create and detail
readback. No production module moved or changed, no test was deleted, and
nine integration test sites were ported. Production legacy importers and
manual import-linter violations remain 0 → 0. Pyright and Ruff passed. The
full gate passed 6,245 Python tests with five skips, 71 graph qualification
cases, and 502 UI tests. The standalone qualifier passed eight projection
timing and 63 joined cases. No live database changed.

Wave 8f starts at `a72488be4`. `StepModel`, `TaskModel`, and `AttemptModel`
and the run-to-step relationship were deleted from ORM metadata and public
exports. The CLI projection rebuild no longer clears a task table. The
one-time cleanup command now removes and drops historical copies of all
three tables inside its guarded transaction, and handles a fresh database
where they are absent. A fresh-schema counterexample failed before the
change and passed afterward; disposable tests cover legacy rows, graph
phantom rows, foreign keys, and refusal of progressed graph tasks. Five
legacy-only database tests and five direct relationship checker cases were
deleted; the remaining checker still rejects reintroduction of retired
model and SQL names. Run projector, workflow replay, and slow event
durability cases were ported to the run read model. No graph test was
deleted and no module moved. Production legacy importers and manual
import-linter violations remain 0 → 0. Import smoke, Pyright and Ruff
passed. The full gate passed 6,235 Python tests with five skips, 71 graph
qualification cases, and 502 UI tests. The standalone qualifier passed eight
projection timing and 63 joined cases.
The live dry run still reports 58 legacy runs, 12,037 legacy workflow
events, and zero progressed graph rows. No live database changed.

Wave 8g starts at `70d61b3fc` and applies the one-time cleanup to the live
SQLite database, following the owner's explicit decision to modify it directly
without a migration. No production module moved, no code or test was deleted,
and the production legacy importer count and import-linter violations remain
0 → 0. Before the live application, a consistent copy of `orchestrator.db` was
cleaned as a disposable rehearsal: its 58 legacy runs were removed, its 225
graph runs remained, all five retired tables were absent, and SQLite reported
zero foreign-key violations and `quick_check = ok`. The live API showed no
active runs. The main-checkout development service and its orphaned backend
and frontend processes were stopped; ports 8000 and 5173 were closed.

The command created a SQLite backup at
`/Users/peter/code/task-world/orchestrator.db.bak-20260929T074150Z`
(7,196,573,696 bytes; 283 original runs; `quick_check = ok`), then deleted
the 58 legacy run records, 12,037 legacy workflow SQL events, 73 legacy
steps, 105 legacy tasks, 114 legacy attempts, 108 cost rows, 108 interaction
rows, and 2 legacy clarification request/response records. It also removed 241
empty graph step rows and 94 empty graph task rows that Wave 2c no longer
uses. The result has 225 graph runs and 104,721 SQL events, zero rows in all
cleanup inventory categories, none of the five retired tables, zero
foreign-key violations, and `quick_check = ok`. The cleanup does not operate
on git branches or worktrees, satisfying D10. A post-application dry run
reported zero legacy or obsolete graph rows. The deterministic decision-v1
graph lifecycle smoke completed with seven finalized executions, passed
checks, zero active leases, and zero pending outbox messages. Wave 8f's full
gate remains the code gate: 6,235 Python tests passed with five skips, 71
graph qualification cases, 502 UI tests, zero Pyright errors, and clean Ruff
and pre-commit checks.

The service remains stopped. Its main-checkout code has not yet incorporated
this branch and still expects the retired tables; restarting that old code
against the cleaned database would be unsafe. In particular, its old startup
cleanup could delete a worktree whose run row was removed, whereas Wave 7q
preserves those worktrees. The active secondary JSONL history file remains
intact: 663 entries in that file refer to the deleted legacy run IDs. Numerous
archived JSONL segments also remain and were not audited for legacy records.
Normal startup skips bootstrap because `events_v2` is populated; an
empty-database bootstrap from those unfiltered journals could recreate legacy
records. Preserve the database and backup, and avoid that bootstrap until the
archive policy is decided. No journal, branch, or worktree was deleted.

## Main-checkout integration, 2026-09-29

The cleaned live database was copied again to
`/Users/peter/code/task-world/orchestrator.db.bak-postcleanup-20260929T160724Z`
before the new code started. SQLite verified `quick_check = ok`, zero foreign-key
violations, 225 retained graph runs, 104,721 SQL events, and zero legacy runs
in that copy. Three pre-existing untracked review files that collided with
tracked files in this branch were preserved under
`/Users/peter/code/task-world/.orchestrator/integration-preserved-20260929T160724Z/`.
The main checkout then fast-forwarded to the legacy-removal branch.

Live startup exposed two graph-history issues. A safely quiescent orphaned run
whose source repository no longer exists prevented a pause from applying;
`c47a905b0` permits that pause only when no active graph lease or unresolved
outbox effect remains. An older projection schema made the whole run-list API
return 500; `f96eb366b` retains run metadata and reports
`graph_step_summary_available = false` for that run instead of fabricating a
task summary. Both fixes passed failing-before/passing-after integration cases,
the full pre-commit gate, and standalone graph qualification before the main
checkout fast-forwarded to `f96eb366b`.

The backend now serves `/health` and the React dashboard on ports 8000 and
5173. `GET /api/runs?limit=300` returned all 225 distinct retained graph runs
without a 500. Of these, 121 report unavailable old graph step summaries.
Historical run obligations with missing worktrees or active leases remain
blocked; they were not cancelled or removed. No new API-created run has yet
been started or progressed. A live canary awaits the operator-selected agent
runner required by `AGENTS.md`, even for an empty graph that dispatches no
agent. The secondary JSONL remains intact, including its archived segments.
