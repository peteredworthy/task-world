# Architecture simplification implementation review — 22 September 2026

The implementation makes substantial progress, but the series is not ready to be treated as fully accepted. Command implementations, decision families, UI content, bounded readers, and several runtime effects have real new owners. Submission and completion still contain unfinished extractions, and two submission regressions need correction before further refactoring.

Review target: the current files in `/Users/peter/code/task-world`, compared with the [revised slice plan](architecture-simplification-2026-09-16.md), its [progress record](architecture-simplification-2026-09-16-progress.md), and the [legacy-engine decision](architecture-simplification-2026-09-16-legacy-engine-decision.md). This review creates documentation only. It does not change application code, execution defaults, the live database, or server configuration. Validation uses existing tests and disposable fixtures; no paid model execution was requested or performed.

Findings below distinguish reproducible behavior failures from incomplete architectural work. Historical failure notes in the progress record are not fresh validation results. Priorities mean **P1: restore runtime behavior or required acceptance coverage**, **P2: complete the agreed extraction or contract**, and **P3: optional subsequent design**.

## What was implemented successfully

| Original slices | Current implementation | Assessment |
|---|---|---|
| 01–06: detail UI, trace accounting, dialog frame, run board | Shared `AttemptContent`, `FanOutContent`, `AutoVerifyResults`, `taskDisplayShared`, `traceAccounting`, `DialogFrame`, and `RunBoard`; both detail shells import shared content | Substantial consolidation. UI tests, lint, and type checking pass. |
| 07–09: shared graph tool catalog | [`graph_tool_catalog.py`](../../src/orchestrator/runners/graph_tool_catalog.py), used by Codex and FastMCP; `submit` still delegates to its canonical contract | Real shared metadata/schema ownership. The invalid-argument MCP contract remains broken; see F04. |
| 10–11f: decision contracts and families | [`decision_contracts.py`](../../src/orchestrator/graph/decision_contracts.py) has the immutable family catalog; [`decisions.py`](../../src/orchestrator/graph/decisions.py) delegates to named family modules | The former decision implementation has been split by responsibility. |
| 12–14b: command extraction | `graph/_commands.py` is absent; [`commands/__init__.py`](../../src/orchestrator/graph/commands/__init__.py) registers family handlers using `CommandInvocation` | Real ownership transfer. A test still introspects the old signature; see F03. |
| 15–17d: API schemas, presenters, bounded readers | [`api/schemas/graph.py`](../../src/orchestrator/api/schemas/graph.py), `api/presenters`, and named runtime reader modules; shared [`region_presentation.py`](../../src/orchestrator/graph/region_presentation.py) | Implementations have moved. Readers still import contracts/helpers from `store.py`; a lower-level read-contract owner is a possible later cleanup. |
| 18a: summary/reference writers | [`maintained_writers.py`](../../src/orchestrator/graph_runtime/maintained_writers.py) stages summary and reference rows using the supplied session | Actual write logic moved. The other writer families did not complete the same transfer; see F07. |
| 19–21, 25a–25c: process/check/session/effect boundaries | `process_ownership.py`, `check_execution.py`, `_AgentExecutionSession`, `snapshot_publication.py`, `snapshot_cleanup.py`, `runner_recovery.py` | Useful concrete owners. The dispatch test fixtures need repair after collaborator construction changed. |
| 22–24: submission and completion | `decision_submission.py`, `general_submission.py`, `completion.py` | Partial. Two runtime regressions, parallel submission implementations, dead code, and a completion forwarding loop remain; F01–F02 and F05–F06. |
| 26–29: reliable-plan policy/constructors, qualification fixtures, path validation | Named reliable-plan modules; shared qualification fixture module; [`config/path_validation.py`](../../src/orchestrator/config/path_validation.py) | The intended modules exist and callers use them. Config no longer imports graph for authority-pattern validation. |
| 30: legacy-engine decision | Separate sourced parity/retirement document | Correctly retains both engines. It is a decision record, not evidence that legacy behavior can already be retired. |

This is an ownership audit supported by the checks below, not a claim that every historical transport schema or event sequence was independently compared against a pre-refactor checkout.

## Required follow-on work

### F01 — P1: implement the missing general-submission projection reader

**Evidence:** [`GeneralSubmissionRuntime`](../../src/orchestrator/graph_runtime/general_submission.py#L112) requires `read_projection`. [`_require_planner_patch`](../../src/orchestrator/graph_runtime/general_submission.py#L499) calls it for managed, non-decision, non-gap reliable-plan planners. [`_GeneralSubmissionRuntimeAdapter`](../../src/orchestrator/graph_runtime/dispatch.py#L1778) does not implement it. The adapter is cast to the protocol at [construction](../../src/orchestrator/graph_runtime/dispatch.py#L2707), so the current type check does not catch the missing member.

**Observed failure:** `test_planner_probe_uses_real_dispatch_schema_and_stops_before_downstream` fails through real dispatch and scripted Codex transport with:

```text
AttributeError: '_GeneralSubmissionRuntimeAdapter' object has no attribute 'read_projection'
```

This reproduced in the full suite and in an isolated run. The planner cannot finish its submission; dispatch records an execution failure.

**Work:** expose the controller's fresh projection read through the adapter. Replace the protocol casts and `executor: Any` seams with checked, appropriately narrow dependencies. Do not substitute the dispatch-time projection for the required fresh read.

**Acceptance:** the isolated planner-probe test passes; managed advisory/general reliable-plan submissions exercise this branch; Pyright checks adapter conformance without a cast hiding missing members. Keep stale-authority rejection coverage.

### F02 — P1: preserve typed rejection diagnostics and stop behavior

**Evidence:** [`ExecutionSubmissionCoordinator.submit`](../../src/orchestrator/graph_runtime/general_submission.py#L475) catches `DecisionAnswerBudgetExhaustedError` and `DecisionAnswerDeliveryConflictError`, converts them to strings, and passes them to [`_rejected_ack`](../../src/orchestrator/graph_runtime/general_submission.py#L656). That helper classifies a new generic `ValueError`, discarding the original error type.

Direct execution of the current acknowledgement helper with real error/context objects produced:

| Error | Required classification from `classify_failure(error)` | Current acknowledgement |
|---|---|---|
| `DecisionAnswerBudgetExhaustedError` | `budget_exhaustion`, next action `stop`, correction disallowed | `answer_validation`, next action `correct_answer`, correction allowed |
| `DecisionAnswerDeliveryConflictError` | `stale_binding`, next action `refresh_binding`, correction disallowed | `answer_validation`, next action `correct_answer`, correction allowed |

[`submission_rejection_requires_stop`](../../src/orchestrator/runners/types.py#L118) consequently returns **false** for both current acknowledgements. [`stop_runner_after_noncorrectable_rejection`](../../src/orchestrator/graph_runtime/dispatch.py#L1251) therefore omits the stop hook. Setting the session's budget-exhausted boolean does not repair the response or stop decision. The decision submission implementation still raises these typed errors at its durable rejection/delivery checks.

**Work:** classify the original exception and carry that diagnostic through the acknowledgement; preserve its category, next action, correction permission, and any available evidence references. Do not infer error type from message text.

**Acceptance:** cover an already-exhausted execution receiving another delivery and reuse of a delivery ID with different content through the runner-facing coordinator. Assert the returned diagnostic, stop-hook invocation, no additional accepted records, and durable budget behavior after restart. Include the existing decision recovery crash matrix. The pure classifier tests alone cannot catch this conversion bug.

### F03 — P1: restore dispatch acceptance coverage before declaring runtime slices complete

**Evidence:** the default suite has **52 failures in `test_graph_dispatch_on_output.py`**. They fail during executor construction when the extracted snapshot/recovery effects bind `controller.read_projection` at [`dispatch.py`](../../src/orchestrator/graph_runtime/dispatch.py#L2005). [`RecordingExecutor`](../../tests/unit/test_graph_dispatch_on_output.py#L1043) supplies `object()` as its controller; two retry tests supply partial controller objects that also lack this method.

These are fixture/dependency-contract failures, not 52 independently demonstrated production defects. Their consequence is serious: session isolation, late callbacks, MCP cleanup, cancellation, idempotency, output forwarding, and planner submission assertions are not reached. Several of these tests were added as evidence for this very series.

The separate [`test_each_registered_handler_accepts_its_concrete_payload_model`](../../tests/unit/test_lifecycle_command_payloads.py#L64) still selects handler parameter index 3 and raises `IndexError` after the two-parameter invocation refactor.

**Work:** supply real controller/session dependencies using disposable SQLite and explicit injection, or move genuinely pure behavior under the extracted owner so it can be exercised directly. Keep joined tests traversing production dispatch. Update signature inspection to the actual `CommandInvocation` plus concrete payload contract; do not simply remove the assertion or relax the payload type.

**Acceptance:** both files execute all applicable assertions and pass. Preserve the existing negative, cleanup, cancellation, and recovery cases. Then rerun the full Runtime group and opt-in runner E2E cases from the plan. Do not label constructor failures as environment failures or carry them forward as an accepted baseline.

### F04 — P2: restore the macro MCP rejection contract

**Evidence:** [`_CatalogFastMCP.call_tool`](../../src/orchestrator/graph_runtime/graph_mcp_tools.py#L183) validates the full argument model before invoking graph routing. [`GraphToolSpec.validate_arguments`](../../src/orchestrator/runners/graph_tool_catalog.py#L281) now rejects `checks=[{"name":"null-check","command_binding":null}]` at that layer.

The production-boundary test [`test_macro_mcp_callback_accepts_omitted_ops_through_controller`](../../tests/integration/test_graph_patch_acknowledgement_recovery.py#L681) first succeeds for a valid macro and tests null `ops`, then fails on the null check binding. It expects bounded graph rejection diagnostics with path `macro_invocations[0].args.checks[0]`; the adapter instead raises `ToolError` containing a Pydantic validation message before the controller sees the proposal. This is a rejection-routing/envelope regression, not a request to accept an invalid check.

**Work:** distinguish malformed transport envelopes from domain-invalid macro proposals. Restore the agreed controller diagnostic path for the latter while retaining model validation and authorization at the proper boundaries. Check Codex as well as actual FastMCP invocation; a shared schema dictionary is insufficient transport parity evidence.

**Acceptance:** the failing test passes unchanged in its invalid-input expectations; omitted/null/extra/required fields have explicit coverage across adapters. Verify rejection evidence/accounting and no new lease or accepted patch for invalid proposals. Any intentional change to the public error contract needs a separate documented decision.

### F05 — P2: finish general/advisory submission extraction and remove dead code

**Evidence:** the nested `submit_handler` [returns immediately to `ExecutionSubmissionCoordinator.submit`](../../src/orchestrator/graph_runtime/dispatch.py#L2728), but **299 lines remain unreachable after that return** (lines 2734–3032). An AST inspection confirmed this straight-line dead block.

There are also **two live staging implementations**:

* Normal callbacks use [`GeneralSubmissionOrchestrator.submit`](../../src/orchestrator/graph_runtime/general_submission.py#L204).
* [`_complete_reattached_submission`](../../src/orchestrator/graph_runtime/dispatch.py#L2487) still calls the 263-line [`GraphDispatchExecutor._submit_callback`](../../src/orchestrator/graph_runtime/dispatch.py#L3965).

Both implement output validation, file-state capture, gate handling, artifact publication, and staging. The `_submit_callback` body is not a thin compatibility delegate. The adapter also contains class-identity inspection for subclass overrides, which complicates converting it into one.

**Work:** make normal and reattached submission use one implementation, with explicit lock and identity inputs. Retain a compatibility entry point only if a caller still needs it, and make it delegate. Replace override introspection with an injected collaborator where needed. Delete the unreachable former handler and imports used only by it.

**Acceptance:** compare normal and restart/reattached staging using real worktrees and durable attempts: duplicate acknowledgement, exact snapshot/lease identity, quality-gate failure, successful staging, and cancellation. Preserve staged-versus-finalized distinctions. Caller search must show one staging algorithm and no forwarding cycle; no runtime submission policy may remain after an unconditional return.

### F06 — P2: move completion behavior, not just its entry points

**Evidence:** [`GraphCompletionCoordinator`](../../src/orchestrator/graph_runtime/completion.py#L79) forwards all four operations to `CompletionRuntime`. Dispatch constructs it as [`GraphCompletionCoordinator(self)`](../../src/orchestrator/graph_runtime/dispatch.py#L2027). Its compatibility methods delegate to the coordinator, which calls back into the executor's `completion_witness_runner`, `completion_finalize_runner`, `completion_resolve_staged_payload`, and `completion_request_recovery` implementations.

Those four executor methods contain **350 lines of actual behavior**, including fresh projection reads, artifact integrity checks, exact completion identity validation, finalization, and recovery commands. The 147-line new module does not own that orchestration. This repeats the forwarding pattern the original review sought to eliminate. [`test_graph_completion.py`](../../tests/unit/test_graph_completion.py) verifies forwarding arguments; it does not establish ownership of completion behavior.

**Work:** move these bodies and their completion-specific helpers into the completion owner. Inject typed lower-level services for projection access, durable commands, artifacts, worktree operations, locking, and the clock. Keep executor task/process lifetime local. Remove the executor callbacks that merely provide the moved algorithms.

**Acceptance:** tests call the real completion owner against disposable durable state, including corrupt staged payloads, mismatched witnesses, failed runner return, repeated finalization, and restart. The current E2E/crash tests must still pass, and neither the coordinator nor its dependencies may call back into executor completion implementations.

### F07 — P2: complete maintained-writer ownership for slices 18b–18d

**Evidence:** [`GraphEventStore.__init__`](../../src/orchestrator/graph_runtime/store.py#L2353) injects callbacks to its own `*_in_transaction` methods into `GraphMaintainedReadModelWriter`. The [writer entry points](../../src/orchestrator/graph_runtime/maintained_writers.py#L241) invoke those callbacks; when one is absent, they construct another `GraphEventStore` and call the same implementation there.

The store still implements node-detail maintenance, checkpoint/snapshot advancement, archival rebuild, usage reset, and usage append: **566 lines across five methods**, plus associated helpers. Transaction ownership has remained explicit, but behavior ownership has not moved. These are not merely compatibility wrappers around new implementations.

**Work:** complete three bounded slices:

1. Move node-detail maintenance and its private helper closure into its writer owner.
2. Move complete runtime checkpoint and bounded snapshot maintenance, preserving their different contracts.
3. Move usage and archival maintenance, retaining rebuild/append equivalence and idempotency.

Each owner receives the caller's existing session and typed inputs. Keep append validation, event/outbox ordering, and commit/rollback ownership in `GraphEventStore` or the maintenance caller. Remove the callback-to-store algorithms and fallback store construction. Shared read contracts/packing primitives can move to a narrowly named lower-level module if needed to break the current dependencies.

**Acceptance:** the existing [maintained-writer rollback tests](../../tests/integration/test_graph_maintained_writers.py) still prove atomic rollback using fresh sessions, but now traverse the extracted implementations. Add or retain append/rebuild equivalence, checkpoint-tail/full-replay equivalence, complete-versus-bounded state, artifact authorization, and no-double-count usage checks. Run Writes, Reads, and the ten-file projection closure suite. No writer commits independently.

### F08 — P2: repair import violations and reconcile the published architecture rules

The existing checker fails for three migrated test imports:

* [`test_graph_api_projection.py:17`](../../tests/unit/test_graph_api_projection.py#L17)
* [`test_graph_api.py:21`](../../tests/integration/test_graph_api.py#L21)
* [`test_graph_node_detail_read_models.py:12`](../../tests/integration/test_graph_node_detail_read_models.py#L12)

They import `orchestrator.api.presenters` across the module boundary. Export needed supported presenters through `orchestrator.api`, migrate these callers, and rerun the checker. Do not add exceptions.

Separately, [`docs/ARCHITECTURE.md`](../ARCHITECTURE.md#L851) still says nine canonical modules, permits direct root-file imports, and says `orchestrator/executor.py` was removed. AGENTS names ten modules and requires public-facade imports; twelve immediate source packages have `__init__.py`, including `artifacts` and `graph_runtime`; the [executor shim](../../src/orchestrator/executor.py) exists. [`check_module_imports.py`](../../scripts/check_module_imports.py#L27) still lists nine modules.

**Work:** correct factual documentation now, identify supported application modules versus compatibility surfaces, and document the enforcement gap explicitly. Broader rule enforcement/facade pruning requires a caller inventory and its own migration; it should not be smuggled into the three test fixes or weakened to match existing violations.

**Acceptance:** the three test imports pass the current checker, the directory map/rules describe actual source, and later enforcement work has an explicit scope and no new exemptions.

### F09 — P2: close the reproduced semantic-repair and recovery-readback failures

The opt-in acceptance run reproduced three failures beyond the default suite:

* Two [`FR08 semantic-plan repair cases`](../../tests/integration/test_graph_fr08_acceptance.py) expect HTTP 200 but receive **409**, with `semantic plan revision must declare a required semantic_artifact output`. The check is in [`reliable_plan_policy.py`](../../src/orchestrator/graph/reliable_plan_policy.py#L186). Reconcile the authored repair fixtures with the supported semantic-output contract. If the fixtures are obsolete, update their declarations and retain explicit negative coverage for missing declarations; do not remove the validation to make repair tests pass.
* [`test_fr15_rejected_file_state_revokes_write_lease_and_retries_cleanly`](../../tests/integration/test_graph_fr15_acceptance.py#L263) reaches the public `graph/final-blockers` read after running the secret-rejection/retry lifecycle, but gets **503** instead of 200. The [route](../../src/orchestrator/api/routers/graph.py#L1336) reads the maintained `final_blockers` archival view. Trace the response's unavailable-owner/position detail, append/maintenance path, and completion boundary to determine why current readback is unavailable. Preserve the intentional stale-model error contract; do not add request-time full replay or return an empty blocker list as a fallback.

These failures were also mentioned historically, but this review reproduced them on the current source. Their introduction date and final root causes are not established here. Both remain acceptance work, rather than proof that the extraction introduced three new defects.

**Acceptance:** all four acceptance files in the validation command below pass. The repair cases exercise legal authored outputs and still reject illegal ones; the recovery case reaches its post-readback assertions, including lease revocation, cleanup, successful retry, and final blocker state.

## Order and completion evidence

Recommended sequence: **F01 and F02 → F03, F04, and F09 → F05 → F06 → F07's three writer slices → F08**, followed by a fresh series acceptance audit. The small F08 test-import repair can happen earlier.

The closing audit should update the progress record to distinguish **implemented**, **behavior verified**, and **ownership extraction complete**. In particular, reopen the affected portions of 18b–18d, 22–24, and their runtime acceptance evidence. The current claim that store/dispatch compatibility methods are uniformly thin delegates is contradicted by F05–F07. Keep historical handoffs as history; replace the current summary with verified owners, remaining callers, current failures, and exact check results.

Do not spend another series merely dividing large files. The acceptance criterion is a single production implementation with callers migrated, obsolete bodies removed, and relevant behavior tests actually reaching their assertions.

## Fresh validation

Commands ran from the repository root on 22 September. Python invocations used `UV_CACHE_DIR=/tmp/task-world-uv-cache` to keep cache writes in an allowed location. Results describe this checkout and environment; no pre-refactor comparison was run.

| Check | Result |
|---|---|
| `make test` | **6,464 passed, 67 failed, 5 skipped**; 117.91 seconds. Default markers exclude slow/E2E tests. |
| Isolated planner-probe test from F01 | **1 failed**; reproduced missing adapter method through scripted production transport. |
| Isolated MCP callback and handler-signature tests from F03/F04 | **2 failed**; reproduced contract/signature failures without relying on suite order. |
| Ten-file projection closure command from AGENTS, `--run-slow -n 0` | **809 passed**. |
| `uv run python examples/recovery/deterministic_lifecycle.py` | **Passed**: graph/workflow completed, seven finalized executions, exact candidate, checks passed, zero active leases, owned processes, or pending outbox items. Scripted infrastructure evidence only. |
| `uv run pytest --run-slow -n 0 tests/integration/test_reliable_plan_product_path_qualification.py` | **10 passed**; 457.75 seconds, including joined decision-v1 correction/failure cases. |
| Runner E2E plus FR08/FR14/FR15, `--run-slow --run-e2e -n 0` | **33 passed, 3 failed**; 71.28 seconds. All runner E2E and FR14 cases passed; two FR08 failures and one FR15 failure remain (F09). |
| `npm --prefix ui test` | **61 files, 488 tests passed**. |
| `npm --prefix ui run typecheck` and `npm --prefix ui run lint` | Passed. |
| `uv run ruff check src` | Passed. |
| `uv run pyright` | **0 errors, 0 warnings, 0 informations**; the cast-hidden adapter defect still exists. |
| `uv run python scripts/check_graph_projection_boundaries.py` | Passed. |
| Signal-routing checker on the inspected submission/completion/writer/effect runtime modules | Passed. |
| Module-import checker on the three presenter-consuming test files in F08 | **Failed: three violations**. |

Default-suite failures break down as follows; they should not be collapsed into a single “baseline” category:

| Failure family | Count | Interpretation and next action |
|---|---:|---|
| Dispatch fixture construction | 52 | F03: assertions are not reached. Repair real injected dependencies. |
| Planner probe | 1 | F01: missing runtime adapter method. |
| Handler signature | 1 | F03: introspection still assumes the old handler signature. |
| Macro MCP null-check diagnostics | 1 | F04: domain rejection replaced with transport `ToolError`. |
| Diagnostic CLI localhost socket binding | 8 | Sandbox `PermissionError`; rerun where the disposable local listeners are permitted. |
| Supervisor process-group inspection | 2 | Darwin/sandbox `sysctl` permission failures; require an environment with process inspection support. |
| Disposable gate dependency installation | 1 | DNS failure resolving the build dependency `hatchling`; provide the required build cache/network access. |
| Exact-checkout gate workspace | 1 | Cannot create `.git/worktrees/snapshot` in this checkout; rerun in a permitted isolated worktree/checkout. |

The last four rows account for **12 environment-constrained failures**. They remain unverified, rather than passes. This review reports failures instead of modifying implementation or tests because the requested deliverable is an implementation review and follow-on work document.

Reproduction commands for the primary failures:

```bash
uv run pytest -n 0 tests/integration/test_recovery_model_phase_probe.py::test_planner_probe_uses_real_dispatch_schema_and_stops_before_downstream
uv run pytest -n 0 tests/unit/test_graph_dispatch_on_output.py tests/unit/test_lifecycle_command_payloads.py
uv run pytest -n 0 tests/integration/test_graph_patch_acknowledgement_recovery.py::test_macro_mcp_callback_accepts_omitted_ops_through_controller
uv run pytest --run-slow --run-e2e -n 0 tests/integration/test_graph_runner_e2e.py tests/integration/test_graph_fr08_acceptance.py tests/integration/test_graph_fr14_final_gate_acceptance.py tests/integration/test_graph_fr15_acceptance.py
uv run python scripts/check_module_imports.py tests/unit/test_graph_api_projection.py tests/integration/test_graph_api.py tests/integration/test_graph_node_detail_read_models.py
```

F02 was reproduced by passing both typed exceptions through `_rejected_ack` and comparing its diagnostic and `submission_rejection_requires_stop` with `classify_failure(original_exception)`. It needs permanent coordinator-level regression coverage as specified above; no test file was added during this review.

## Size measurements and optional later work

The current inventory counts physical lines in production Python under `src` and TypeScript/TSX under `ui/src`, excluding UI test files/directories. These are navigation metrics, not acceptance thresholds.

| Area/file | 16 September review | Current checkout |
|---|---:|---:|
| Backend | 306 files / 147,580 lines | 343 files / 153,451 lines |
| UI implementation | 148 files / 27,611 lines | 154 files / 27,339 lines |
| Backend files over 1,000 lines | 34 | 37 |
| UI files over 1,000 lines | 4 | 0 |
| `graph/_commands.py` | 7,728 | Removed |
| `graph_runtime/store.py` | 7,656 | 5,909 |
| `api/routers/graph.py` | 4,581 | 1,880 |
| `GraphDispatchExecutor._run_agent` | 861 | 737, including the 299 unreachable lines |

The historical inventory is not an exact predecessor diff. The backend's increase of 5,871 lines may include concurrent feature work and added safeguards; it cannot be attributed entirely to this refactor. It also cannot support a claim of measured net code reduction. Future completion records should measure the scoped change and identify deleted independent behavior owners separately from file movement.

After the required fixes, the following remain reasonable **P3 design candidates**, not automatic implementation assignments:

| Candidate | Evidence / boundary for a later plan |
|---|---|
| Prompt ownership | Graph runtime prompts and runner prompt assembly remain separate substantial owners. Inventory shared role instructions, then retain only transport guidance in runner wrappers; keep schemas/hashes unchanged. |
| Read contracts and remaining views | Extracted readers still import shared models/budgets/helpers from `store.py`. Audit those dependencies before introducing another facade. Preserve query budgets, stale-position errors, artifact authorization, and offline replay use cases. |
| DB/workflow and envfile/workflow dependency direction | DB projection/bootstrap modules still import workflow events; `envfiles/lifecycle.py` imports `WorkflowEvent`. Design injected registration/event ports without broadening the current refactor. |
| Projection/compiler/test organization | `graph/projections.py` remains 6,642 lines. Factor only around real ownership needs; preserve the five-file immutable projection boundary and all replay/recovery cases. |
| Legacy execution | Follow the existing decision record. Conditions/repeats, script tasks, caller parity, historical recovery/readback, and rollback evidence are prerequisites to routing or retirement changes. |

These candidates should follow restoration of runtime correctness and acceptance coverage. None requires changing execution defaults or retiring the legacy engine now.
