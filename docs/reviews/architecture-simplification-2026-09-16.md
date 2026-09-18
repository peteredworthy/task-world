# Architecture simplification review — 16 September 2026

The largest opportunity is to give each behavior one owner. Several earlier extractions created wrappers or parallel representations while leaving the original implementation in place. Splitting those files again without removing the indirection would improve navigation but do little to reduce code.

I recommend starting with shared task-detail UI, a canonical runner tool catalog, and completing the graph command extraction. Next, separate graph persistence, execution, and presentation by responsibility. Consolidating legacy and graph execution offers the largest potential deletion, but requires a product decision and demonstrated feature parity.

This is a static review of the current checkout. No application code, database, server state, or Git state was changed. Counts include blank lines and comments. Generated coverage, lockfiles, fixtures/data, documentation, and worktrees are excluded from the source inventory. All oversized production files were inspected for structure; key execution and persistence paths were read in detail. The auxiliary inventory is a structural triage, not an assertion-by-assertion test review. No tests or benchmarks were run, and no runtime performance improvement is claimed.

## Size and concentration

| Area | Files | Lines | Files over 1,000 lines |
|---|---:|---:|---:|
| Backend, `src/` | 306 | 147,580 | 34 |
| UI implementation, excluding tests | 148 | 27,611 | 4 |
| UI tests | 27 | 5,815 | 0 |
| Python tests and helpers, `tests/` | 460 | 214,928 | 45 |
| Scripts | 29 | 9,839 | 2 |
| Examples | 5 | 3,414 | 1 |

The graph kernel is 46,212 lines and graph runtime 28,856: together 50.9% of the backend. The ten largest backend files contain 53,173 lines, or 36.0%. This concentration makes a focused refactor more useful than a repository-wide file-size campaign.

Most backend complexity is not verbatim duplication. A narrow AST comparison found only two groups of identical function bodies of at least 16 lines: region-snapshot presentation in the store/API, and a Git subprocess helper. That check does not detect near-duplicates, different representations of the same policy, or repeated control flow. The recommendations below mainly address those forms of duplication.

## Recommended architectural changes

### 1. Complete the graph command extraction

**Evidence:** [the registry and dispatcher](/Users/peter/code/task-world/src/orchestrator/graph/commands/__init__.py:124) already select typed handlers, but [record handlers](/Users/peter/code/task-world/src/orchestrator/graph/commands/records.py:29) discard unused arguments and call back into the 7,728-line `_commands.py`. That file ends with a block of [aliases exposing its private implementations](/Users/peter/code/task-world/src/orchestrator/graph/_commands.py:7702). The lifecycle, scheduling, callback, patch, and record adapter files collectively add 620 lines around that implementation; not all of those lines are removable, but the extra layer is real.

Move each implementation and its private helpers into the command family that actually owns it. Keep the existing explicit command registry. Put event creation/serialization and lease identity helpers in small, specific modules, rather than another catch-all `common.py`. Give handlers a typed invocation context containing their shared inputs; retain command-specific Pydantic payloads.

The desired call path is `validate command → family handler → domain policy → events`. Remove the forwarding functions and old aliases as callers migrate. Scheduling repair policy, callback record acceptance, and final-gate policy deserve their own units because they are substantial behaviors, not merely helper collections.

**Benefit:** eliminates adapter indirection and makes ownership visible. Most of the initial change is movement; the actual reduction comes from removing adapters and repeated signature plumbing.

**Guardrail:** preserve event order, rejection details, callback idempotency, and event serialization. Compare emitted events and replayed projections using deterministic clocks/IDs, including stale and duplicate commands.

### 2. Separate graph writes, maintained read models, and presentation

**Evidence:** [GraphEventStore](/Users/peter/code/task-world/src/orchestrator/graph_runtime/store.py:2412) combines append validation, journal publication, artifact authorization, checkpoints, read-model maintenance, archival packing, health queries, evidence digests, and node-detail queries. [append_events](/Users/peter/code/task-world/src/orchestrator/graph_runtime/store.py:2448) updates several of these inside one transaction. Meanwhile, [the graph API router](/Users/peter/code/task-world/src/orchestrator/api/routers/graph.py:146) contains hundreds of lines of schemas followed by multiple families of response builders before the endpoints begin at line 3,569.

Use three explicit responsibilities:

- An event repository for append/position/replay, still used through `GraphController` for production commands.
- Read-model writers and readers for checkpoints, summaries, node details, archival views, usage, and artifact references. Writers share the caller's session and transaction.
- API schemas and presenters that consume typed, bounded query results.

Prefer one canonical response builder per view. Existing `events`, `projection`, `snapshot`, `summary`, and `view` entry points should converge through normalization instead of separately rebuilding the response. Some event-based helpers are exposed through API facades and used by tests; migrate those tests to exercise the production bounded path before removing an alternate implementation. Preserve a separate offline replay adapter where it serves a real use case.

There is an exact duplicated region-snapshot mapping at [store.py:123](/Users/peter/code/task-world/src/orchestrator/graph_runtime/store.py:123) and [graph.py:2025](/Users/peter/code/task-world/src/orchestrator/api/routers/graph.py:2025). Give that public representation one typed owner. More broadly, consolidate packing/truncation mechanics while keeping explicit per-view budgets and omissions.

**Benefit:** moderate code reduction from shared renderers and packing; much better isolation of the 7,656-line store and 4,581-line router.

**Guardrail:** do not combine runtime checkpoints with response-bounded snapshots. Runtime recovery needs complete state; the API deliberately exposes bounded state. Do not introduce request-time full-history replay, lose artifact-reference authorization, or commit any read-model writer independently of the event/outbox transaction.

### 3. Give each graph execution a small submission coordinator

**Evidence:** [GraphDispatchExecutor._run_agent](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:2334) is 861 lines. It owns numerous booleans, nested callbacks, rejection accounting, MCP registration, runner execution, submission, and completion handling. The enclosing file also manages process ownership, check worktrees, dependency provisioning, snapshot publication/cleanup, and recovery. [Decision submission](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:3635) and [general submission](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:4044) are separate large paths.

Keep `GraphDispatchExecutor` responsible for dispatch and task ownership. Extract:

- A per-execution session with explicit typed state and scoped callbacks.
- Submission orchestration: decode the selected contract, check current authority, validate, stage, return acknowledgement.
- Completion orchestration: witness runner return, capture final boundary, finalize or request recovery.
- Check execution/workspace management.
- Process ownership and quiescence.
- Snapshot publication, cleanup, and recovery effects.

Share orchestration only where the semantics agree. Decision-v1, advisory recovery, and legacy callbacks can retain explicit decoding policies. Re-resolve authority at the existing freshness boundaries; computing applicability once at dispatch must not become a stale authority cache.

**Benefit:** removes repeated protocol branching and reduces the amount of execution state held in closure variables. A typed state model also makes invalid combinations easier to rule out.

**Guardrail:** staged submission is not accepted completion. Preserve the completion witness, exact snapshot/lease identities, rejection budgets, cancellation draining, and process-external worktree ownership. Avoid a universal runner base class or a generic workflow framework.

### 4. Extend the existing canonical submission contract to the whole tool catalog

**Evidence:** [submission.py](/Users/peter/code/task-world/src/orchestrator/runners/submission.py:87) already generates one `submit` schema for all adapters. But [Codex dynamic tool construction](/Users/peter/code/task-world/src/orchestrator/runners/agents/codex/common.py:379) is 627 lines of separately maintained tool descriptions/schemas, while [graph MCP construction](/Users/peter/code/task-world/src/orchestrator/graph_runtime/graph_mcp_tools.py:312) defines the same macro surfaces through function signatures and manual argument dictionaries. Macro argument models already exist in [macros.py](/Users/peter/code/task-world/src/orchestrator/graph/macros.py:176), and routing is already shared.

Introduce a canonical typed tool specification with name, description, input model/schema, and normalized invocation. Generate the provider-facing catalogs from it. Keep transport differences in small adapters, including MCP's patch argument wrapping, grade aliases, schema dialect constraints, omitted versus null arguments, and response envelopes. Reuse the existing authorization/order functions in `planner_tools.py`.

Likewise, have the graph prompt layer own graph-role instructions, with runner prompt wrappers adding only transport instructions. Both CLI and Codex currently build substantial prompt sections alongside runtime prompt generation.

**Benefit:** tangible deletion of schema dictionaries, argument copying, and duplicated prompt instructions. Future contract changes have fewer independent edit sites.

**Guardrail:** compare advertised schemas and accepted/rejected arguments across the actual transport adapters. Preserve the current schema hashes for authored decision contracts unless a deliberate contract version change is intended.

### 5. Separate decision families and reliable-plan policy from general graph mechanics

**Evidence:** [decisions.py](/Users/peter/code/task-world/src/orchestrator/graph/decisions.py:129) combines authored models, schemas/hashes, evidence resolution, compilation, applicability, and submission receipts. Family dispatch is repeated in [schema selection](/Users/peter/code/task-world/src/orchestrator/graph/decisions.py:795), [context resolution](/Users/peter/code/task-world/src/orchestrator/graph/decisions.py:3774), [compilation](/Users/peter/code/task-world/src/orchestrator/graph/decisions.py:3828), and runtime submission. [Patch validation](/Users/peter/code/task-world/src/orchestrator/graph/patch_validator.py:1278) includes a 680-line reliable-plan topology validator; [macros.py](/Users/peter/code/task-world/src/orchestrator/graph/macros.py:1963) has large reliable-plan constructors.

Split authored decision contracts from context resolution and compilation. Group compilation by family: discovery, implementation plan, batch, correction, verification, and work result. Use one explicit immutable family catalog for schema identity and family capabilities, with typed dispatch where family signatures differ. Do not erase those differences behind `Callable[..., Any]`.

Extract reliable-plan topology rules, horizon construction, amendment/correction policy, and finalization policy into cohesive modules within `graph`. The general patch validator should visibly compose structural checks, authority checks, and the applicable semantic checks in a fixed order.

**Benefit:** moderate reduction in repeated selection/schema code and a much clearer boundary between graph mechanics and the product's specific planning workflow.

**Guardrail:** keep the controller authoritative. Macro construction and validation serve different trust boundaries; sharing canonical definitions is useful, deleting independent validation because the constructor emits valid graphs is not. Preserve failure ordering where diagnostics are part of the contract.

### 6. Reuse task-detail content across the two UI shells

**Evidence:** [TaskDetailCard](/Users/peter/code/task-world/ui/src/components/detail/TaskDetailCard.tsx:122) and [InspectorPanel](/Users/peter/code/task-world/ui/src/components/detail/InspectorPanel.tsx:98) duplicate runner formatting, script detection, filename extraction, and the entire `AutoVerifyResults` component. Five named functions are exact copies. Attempt grades, attempt details, prompts, events, and fan-out child sections are near-duplicates with layout differences.

Extract shared `AttemptSummary`, `AttemptGrades`, `AutoVerifyResults`, `PromptBlock`, and fan-out content, plus pure display helpers. Keep card expansion and inspector navigation in their own shells. Share a data hook only where loading requirements agree; do not cause collapsed cards to fetch every attempt or log.

Use a common dialog frame for focus handling, Escape, backdrop, and scroll locking. [ConfirmDialog](/Users/peter/code/task-world/ui/src/components/ConfirmDialog.tsx:1) is an existing starting point; keep action-specific content and pending behavior in the individual dialogs. The 1,050-line RunCard contains its own revert modal and full task/step board.

**Benefit:** the most direct, low-risk code reduction in the review. Shared content also prevents the inspector and timeline from reporting the same attempt differently.

**Guardrail:** preserve full confirmation modals, keyboard behavior, logs loading, graph/legacy presentation differences, and the exact token-accounting labels in trace views.

### 7. Choose a destination for the legacy execution path before investing heavily in it

**Evidence:** execution mode remains explicitly [legacy or graph](/Users/peter/code/task-world/src/orchestrator/config/models.py:668). [SignalConsumer](/Users/peter/code/task-world/src/orchestrator/workflow/signals/consumer.py:988) branches into separate execution owners. `WorkflowService` is 5,059 lines, `AgentRunnerExecutor` 2,036, and legacy transitions 1,442. These files also contain shared or still-needed behavior, so their combined size is not a deletion estimate.

If graph execution is the intended destination, make a parity matrix for conditional/repeated steps, manual gates, scripts, fan-out and child oversight, clarifications, recovery, worktree operations, completion/merge actions, and external REST/MCP calls. Route supported new runs to the graph compiler only after equivalent behavior is demonstrated. Retain explicit legacy execution for runs that still need it and historical readback independently of execution support.

If both engines are permanent, extract shared application services for worktree lifecycle, run queries, and completion, and put legacy-only behavior behind a named engine adapter. Resolve execution mode once at the application boundary rather than spreading it through every layer. Do not try to express every legacy transition as an abstract universal workflow engine.

**Benefit:** the largest potential reduction, but conditional. A safe first step is isolating legacy-only code; removal follows an agreed retirement contract and inventory of callers/routines.

### 8. Simplify dependency direction and make the architecture guide match the code

Static imports show bidirectional dependencies between `config`/`graph`, `db`/`workflow`, `envfiles`/`workflow`, `graph_runtime`/`workflow`, and `runners`/`workflow`. This includes type-only and function-local imports; it is evidence of coupling, not proof of an import-time failure.

Examples worth resolving:

- [Configuration path validation imports the graph facade](/Users/peter/code/task-world/src/orchestrator/config/models.py:598). Move the shared, pure authority-pattern primitive to an appropriately lower-level owner used by both.
- [Database projection code imports workflow events](/Users/peter/code/task-world/src/orchestrator/db/projections/run_state.py:17), while workflow uses the database. Keep generic storage in `db`; consider owning workflow-specific projection registration/mapping in `workflow`, injected into storage at composition time.
- [ExecutorCallbacks](/Users/peter/code/task-world/src/orchestrator/workflow/signals/runtime.py:101) includes callbacks plus shared task/heartbeat maps. Grouping parameters shortened the constructor but did not remove the ownership coupling. Introduce narrow injected ports where there is an actual cross-owner need, and keep mutable runtime ownership local.
- The 1,232-line graph facade is a symptom of a broad public surface. Classify exports as supported cross-module contracts versus implementation/test conveniences before pruning. Splitting exports across more barrels would not solve this.

Documentation currently says [nine canonical modules](/Users/peter/code/task-world/docs/ARCHITECTURE.md:811), while AGENTS names ten and the source has twelve top-level packages including `artifacts` and `graph_runtime`. The import hook still lists nine. The guide also says the root executor shim was removed, but [that shim exists](/Users/peter/code/task-world/src/orchestrator/executor.py:1). Reconcile the guide, AGENTS, and enforcement rules before using them as the basis for a major refactor.

**Benefit:** fewer hidden import dependencies and fewer facades that exist solely to work around them. This is supporting architecture work, not the first source of large line-count savings.

## Oversized production files: suggested boundaries

Every implementation file over 1,000 lines is listed below. Sizes are a prioritization signal, not a target to enforce mechanically. Proposed names describe responsibilities; they are not a prescription to create every named file in one change.

| File | Lines | Recommended factoring |
|---|---:|---|
| [graph/_commands.py](/Users/peter/code/task-world/src/orchestrator/graph/_commands.py) | 7,728 | Move implementations into existing command families; separate callback acceptance, scheduler repair, final-gate policy, event emission. Remove wrapper/alias layer. |
| [graph_runtime/store.py](/Users/peter/code/task-world/src/orchestrator/graph_runtime/store.py) | 7,656 | Event append/replay; checkpoint persistence; bounded collection packing; node-detail, health, evidence, archival and usage read models; artifact-reference queries. Keep transaction coordination explicit. |
| [graph_runtime/dispatch.py](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py) | 6,846 | Dispatch facade; execution session; submission/finalization; process ownership; check execution; snapshot/recovery effects. |
| [graph/projections.py](/Users/peter/code/task-world/src/orchestrator/graph/projections.py) | 6,642 | Extract public view types and pure policy/presentation functions through existing queries. Keep storage-reading reducers in the permitted boundary; see constraint below. |
| [workflow/service.py](/Users/peter/code/task-world/src/orchestrator/workflow/service.py) | 5,059 | Run lifecycle; legacy task lifecycle; fan-out; worktree operations; clarification/approval; run queries. Use composed services with an explicit shared session, not mixins exposing all private fields. |
| [api/routers/graph.py](/Users/peter/code/task-world/src/orchestrator/api/routers/graph.py) | 4,581 | Schemas into `api/schemas`; bounded presenters by view; read routes versus operator actions; artifact access. Converge parallel builders. |
| [graph/decisions.py](/Users/peter/code/task-world/src/orchestrator/graph/decisions.py) | 4,554 | Authored contracts/schema identity; applicability; evidence/context resolution; family compilers; submission receipts. |
| [graph/models.py](/Users/peter/code/task-world/src/orchestrator/graph/models.py) | 3,550 | Foundational graph types/selectors; canonical record families; lifecycle/lease events; runner-boundary events; patch/callback envelopes. Preserve single canonical record ownership and wire schemas. |
| [graph/macros.py](/Users/peter/code/task-world/src/orchestrator/graph/macros.py) | 3,388 | Macro contracts/catalog; basic regions; reliable-plan horizons; amendments/corrections; finalization construction. |
| [graph/patch_validator.py](/Users/peter/code/task-world/src/orchestrator/graph/patch_validator.py) | 3,169 | Normalization; structural topology/ports/cycles; authority/staleness; reliable-plan topology; amendment/corrective evidence. Retain an ordered validation coordinator. |
| [graph_runtime/reliable_plan_scenarios.py](/Users/peter/code/task-world/src/orchestrator/graph_runtime/reliable_plan_scenarios.py) | 2,766 | Qualification runner; scenario families; disposable probe fixtures; graph fact builders. This is called by the API: keep qualification operational, not test-only. |
| [graph_runtime/prompts.py](/Users/peter/code/task-world/src/orchestrator/graph_runtime/prompts.py) | 2,680 | Packet construction/evidence hydration; role renderers; prompt summaries; examples; move submission record construction to its submission owner. Isolate legacy examples. |
| [graph/commands/boundary.py](/Users/peter/code/task-world/src/orchestrator/graph/commands/boundary.py) | 2,304 | Baseline/staging; completion witness/finalization; recovery; validation-environment resolution; cleanup. Share exact-identity validation without combining the lifecycle stages. |
| [runners/agents/codex/common.py](/Users/peter/code/task-world/src/orchestrator/runners/agents/codex/common.py) | 2,054 | Canonical tool catalog adapter; JSON-RPC message parsing; usage normalization; model discovery/selection; prompt wrapper. |
| [runners/executor.py](/Users/peter/code/task-world/src/orchestrator/runners/executor.py) | 2,036 | Worktree preparation; legacy task execution; fan-out execution; verification/recovery; local task supervision. Match the legacy-engine decision. |
| [cli/server_supervisor.py](/Users/peter/code/task-world/src/orchestrator/cli/server_supervisor.py) | 2,031 | Process identity and safe reclaim; evidence persistence; child/collector lifecycle; health/backoff policy. The 843-line supervisor function needs smaller operations, not just a file move. |
| [graph/reliable_plan_evaluation.py](/Users/peter/code/task-world/src/orchestrator/graph/reliable_plan_evaluation.py) | 1,790 | Qualification identities/grants; scenario manifests; evaluation assignments/budgets; metric/report/comparison calculation. Keep evaluation apparatus separate from runtime authority types. |
| [api/routers/runs.py](/Users/peter/code/task-world/src/orchestrator/api/routers/runs.py) | 1,742 | Creation/qualification; lifecycle; response/evidence queries; activity/SSE; step actions; branch/merge operations. Move orchestration behind services. |
| [runners/agents/codex/agent.py](/Users/peter/code/task-world/src/orchestrator/runners/agents/codex/agent.py) | 1,642 | Stdio transport; protocol session; command/tool receipts; quota; execution coordinator. Split the 630-line `execute`, retaining provider-specific behavior. |
| [workflow/signals/consumer.py](/Users/peter/code/task-world/src/orchestrator/workflow/signals/consumer.py) | 1,497 | Signal polling/delivery; lifecycle dispatch; graph liveness reconciliation; local graph-driver ownership/quiescence. Consumer remains sole lifecycle signal owner. |
| [graph/compiler.py](/Users/peter/code/task-world/src/orchestrator/graph/compiler.py) | 1,480 | Routine snapshot/authority compilation; step/planner creation; task/fan-out/check/verifier construction; one explicit compile context. |
| [workflow/engine/transitions.py](/Users/peter/code/task-world/src/orchestrator/workflow/engine/transitions.py) | 1,442 | Task transitions; step progression; repeat expansion; conditional evaluation; completion. Separate decisions from effect application in the 494-line progression function. |
| [graph_runtime/submission_gate.py](/Users/peter/code/task-world/src/orchestrator/graph_runtime/submission_gate.py) | 1,415 | Gate policy/commands; baseline/witness models; command execution; isolated environment/workspace lifecycle. Share lower-level execution only when isolation policies match check execution. |
| [runners/agents/claude_cli/agent.py](/Users/peter/code/task-world/src/orchestrator/runners/agents/claude_cli/agent.py) | 1,406 | Prompt/MCP setup; stream pump; process execution; terminal-submission handling; quota. Keep CLI correction semantics explicit. |
| [workflow/graph_driver.py](/Users/peter/code/task-world/src/orchestrator/workflow/graph_driver.py) | 1,371 | Pure next-action policy; drive loop; lifecycle bridge; lease renewal/orphan recovery. Do not introduce another scheduler beside the graph kernel. |
| [graph_runtime/rejection_evidence.py](/Users/peter/code/task-world/src/orchestrator/graph_runtime/rejection_evidence.py) | 1,359 | Decision receipts; capture; integrity/owner validation; isolated replay; source identity; reliable-plan patch rejection evidence. Preserve private evidence handling. |
| [graph/__init__.py](/Users/peter/code/task-world/src/orchestrator/graph/__init__.py) | 1,232 | Audit and narrow exports by caller responsibility. Keep stable public contracts; avoid another chain of forwarding facades. Low value as a pure size split. |
| [graph/projection_queries.py](/Users/peter/code/task-world/src/orchestrator/graph/projection_queries.py) | 1,227 | Separate pure evidence policy/value types where possible; organize storage queries by group. Storage readers must remain in the existing allowed files. |
| [api/app.py](/Users/peter/code/task-world/src/orchestrator/api/app.py) | 1,210 | Dependency composition; startup recovery; lifespan/background services; MCP mounting; app/router assembly. Preserve dependency injection and shutdown order. |
| [graph/contracts.py](/Users/peter/code/task-world/src/orchestrator/graph/contracts.py) | 1,200 | Contract types; validation/resolution; declarative built-in node/port catalog. Mostly declarative catalog size is lower priority than mixed orchestration. |
| [RunTraceExplorer.tsx](/Users/peter/code/task-world/ui/src/components/detail/RunTraceExplorer.tsx) | 1,169 | Pure token accounting/trace preparation; viewport/selection hook; hierarchy/timeline; attempt and entry detail components. |
| [TaskDetailCard.tsx](/Users/peter/code/task-world/ui/src/components/detail/TaskDetailCard.tsx) | 1,087 | Shared attempt/check/grade/fan-out content with InspectorPanel; retain card-specific expansion and summary. |
| [graph_runtime/joined_reliable_plan_driver.py](/Users/peter/code/task-world/src/orchestrator/graph_runtime/joined_reliable_plan_driver.py) | 1,080 | Scripted runner/factory; case definitions; evidence/outcome assertions; disposable fixture lifecycle; short case driver. Retain production driver path in qualification. |
| [api/routers/tasks.py](/Users/peter/code/task-world/src/orchestrator/api/routers/tasks.py) | 1,055 | Task reads/presenters; legacy commands; prompt composition; attempt-log retrieval/parsing. Move inline request schemas to schemas. |
| [RunCard.tsx](/Users/peter/code/task-world/ui/src/components/dashboard/RunCard.tsx) | 1,050 | Run summary; contextual actions; task card/step board; expanded view; revert modal using shared dialog infrastructure. |
| [InspectorPanel.tsx](/Users/peter/code/task-world/ui/src/components/detail/InspectorPanel.tsx) | 1,043 | Shared task content with TaskDetailCard; inspector navigation/loading; prompt and action dialogs. |
| [api/routers/review.py](/Users/peter/code/task-world/src/orchestrator/api/routers/review.py) | 1,041 | Diff/commit reads; prune/revert operations; test execution; conflict resolution; merge readiness. Move effect orchestration out of route handlers. |
| [graph/command_models.py](/Users/peter/code/task-world/src/orchestrator/graph/command_models.py) | 1,023 | Lifecycle/scheduling commands; callback/patch commands; boundary/recovery commands; shared invocation types. Preserve the explicit command union. |

### Projection factoring constraint

The current architecture deliberately permits physical projection storage access in exactly five files. The [boundary checker](/Users/peter/code/task-world/scripts/check_graph_projection_boundaries.py:40) enforces that. Splitting `projections.py` into arbitrary reducer files would violate the existing rule.

The first pass should move value types and policy/presentation code that can use public queries, leaving storage access in the approved owners. This can materially reduce the file, but may not get the reducer below 1,000 lines. A complete reducer-family split would require an explicit architectural revision to the storage boundary and equivalent enforcement of that narrower package. That is a separate design change, not a reason to disable the checker or scatter direct storage access.

## Suggested sequence and acceptance criteria

| Order | Change | What demonstrates completion |
|---|---|---|
| 1 | Share task-detail content; extract trace accounting and RunCard board/dialog pieces | Duplicate implementations removed; existing UI tests plus focused keyboard, loading, and accounting checks pass. |
| 2 | Canonical tool catalog and decision-family/schema selection | Both transports advertise equivalent intended contracts; missing/extra/null arguments and output envelopes retain their behavior. No accidental schema-hash drift. |
| 3 | Move real command implementations and remove forwarding layer | Same deterministic event sequences/rejections and checkpoint-tail results; `_commands.py` no longer owns the extracted behaviors. |
| 4 | Split store and API presentation | Atomic append/outbox/read-model behavior preserved; bounded reads, stale positions, oversized records, and artifact authorization remain covered. Alternate response paths removed only after caller migration. |
| 5 | Extract execution session, submission/finalization, and effects | Cancellation, late/duplicate callbacks, restart, boundary mismatch, and every existing outbox crash-point scenario still pass. |
| 6 | Isolate reliable-plan policy, qualification fixtures, and application dependency wiring | Pure kernel remains effect-free; server-side qualification still runs and binds genuine results; import ownership is documented/enforced consistently. |
| 7 | Consolidate execution engines if the product direction permits | Feature-parity matrix accepted; new-run routing explicit; historical replay/readback and supported resume cases preserved. Only then delete obsolete execution code. |

Use existing focused tests during each change. For projection changes, retain the documented ten-file closure suite and boundary/performance checks. For execution changes, use real temporary Git/SQLite state and the deterministic joined lifecycle; scripted success proves infrastructure, not model reliability. Run the normal merge gate and hooks without bypasses. Do not run paid model probes as part of a mechanical refactor.

Measure both net implementation lines and the number of independent owners of each behavior. Moving 3,000 lines into six files can be a good maintainability change, but should not be reported as code reduction. Avoid a hard 1,000-line gate that encourages wrappers, arbitrary slices, or unreadable compression.

## Oversized tests and auxiliary code

The test suite is larger than the implementation and contains a 12,562-line command test file. Split it along the same public command families as the production code. Keep scenario setup explicit and centralize only repeated fixture construction. Do not replace independently understandable cases with a generic scenario DSL.

For the larger runtime/API integration files, organize by contract: successful lifecycle, rejection, retries, cancellation/quiescence, restart/replay, bounded reads, and authorization. Retain a few joined end-to-end cases; move detailed pure policy combinations to unit tests. Parameterize cases only when setup and assertions are genuinely identical. Test reduction should remove duplicated coverage, not recovery evidence or negative cases.

The complete auxiliary inventory follows. Suggested slices are based on the file's contract and structural inspection; choose exact boundaries while moving the associated production responsibility.

| File | Lines | Suggested slices |
|---|---:|---|
| [tests/unit/test_graph_commands.py](/Users/peter/code/task-world/tests/unit/test_graph_commands.py) | 12,562 | Lifecycle; scheduling/leases; callback records; patches; decisions; recovery; final gates. Shared event fixtures only. |
| [tests/unit/test_graph_dispatch_on_output.py](/Users/peter/code/task-world/tests/unit/test_graph_dispatch_on_output.py) | 4,169 | Structural checks; authority/staleness; reliable-plan topology; accepted/rejected acknowledgements; replay. |
| [tests/integration/test_graph_decision_runtime.py](/Users/peter/code/task-world/tests/integration/test_graph_decision_runtime.py) | 3,964 | Decision families; evidence/context resolution; compilation; submission identity/staleness; recovery. |
| [tests/integration/test_graph_api.py](/Users/peter/code/task-world/tests/integration/test_graph_api.py) | 3,777 | Topology/regions; node detail; health/evidence; pagination/budgets; operator decisions; artifact authorization. |
| [tests/unit/test_graph_decisions.py](/Users/peter/code/task-world/tests/unit/test_graph_decisions.py) | 3,447 | Decision families; evidence/context resolution; compilation; submission identity/staleness; recovery. |
| [tests/integration/test_graph_runner_e2e.py](/Users/peter/code/task-world/tests/integration/test_graph_runner_e2e.py) | 3,177 | Joined success; sequential horizons; corrective cycle; cancellation/shutdown; restart; bounded failure. Preserve end-to-end coverage. |
| [tests/integration/test_reliable_plan_product_path_qualification.py](/Users/peter/code/task-world/tests/integration/test_reliable_plan_product_path_qualification.py) | 2,448 | Qualification issuance/binding; rejection; scenario results; joined-driver cases. Keep one full product-path smoke. |
| [tests/unit/test_patch_validator.py](/Users/peter/code/task-world/tests/unit/test_patch_validator.py) | 2,436 | Structural checks; authority/staleness; reliable-plan topology; accepted/rejected acknowledgements; replay. |
| [tests/integration/test_graph_sequential_product_path.py](/Users/peter/code/task-world/tests/integration/test_graph_sequential_product_path.py) | 2,400 | Joined success; sequential horizons; corrective cycle; cancellation/shutdown; restart; bounded failure. Preserve end-to-end coverage. |
| [tests/integration/test_graph_event_store.py](/Users/peter/code/task-world/tests/integration/test_graph_event_store.py) | 2,292 | Append/versioning; journal/outbox durability; checkpoints/replay; read-model rebuilding; bounded reads. |
| [tests/unit/test_graph_projection_boundaries.py](/Users/peter/code/task-world/tests/unit/test_graph_projection_boundaries.py) | 2,227 | Storage reads; import rules; alias/provenance tracking; mutation detection; checker regression cases. |
| [tests/unit/test_graph_runner_boundary_commands.py](/Users/peter/code/task-world/tests/unit/test_graph_runner_boundary_commands.py) | 2,188 | Baseline/staging; witness/finalization; mismatch; recovery; cleanup. |
| [tests/unit/test_graph_models.py](/Users/peter/code/task-world/tests/unit/test_graph_models.py) | 2,055 | Topology/selectors; canonical record families; event payloads; serialization and invalid-input cases. |
| [tests/integration/test_graph_run_driver.py](/Users/peter/code/task-world/tests/integration/test_graph_run_driver.py) | 1,985 | Drive-loop decisions; leases; quiescence; lifecycle bridge; restart/recovery. |
| [tests/unit/test_reliable_plan_execution_semantics.py](/Users/peter/code/task-world/tests/unit/test_reliable_plan_execution_semantics.py) | 1,981 | Manifest/contract validation; topology/role semantics; successful qualification; negative cases; evidence/metrics as applicable. |
| [tests/unit/test_pydantic_events.py](/Users/peter/code/task-world/tests/unit/test_pydantic_events.py) | 1,872 | Event families and their serialization/projection contracts; common real-database fixtures. |
| [tests/integration/test_graph_fr08_acceptance.py](/Users/peter/code/task-world/tests/integration/test_graph_fr08_acceptance.py) | 1,846 | Acceptance contract families; minimal joined smoke; detailed failure combinations at their owning layer. |
| [tests/unit/test_graph_driver_logic.py](/Users/peter/code/task-world/tests/unit/test_graph_driver_logic.py) | 1,792 | Drive-loop decisions; leases; quiescence; lifecycle bridge; restart/recovery. |
| [tests/integration/test_graph_liveness_reconciliation.py](/Users/peter/code/task-world/tests/integration/test_graph_liveness_reconciliation.py) | 1,791 | Ownership observations; stalled execution; restart/reattach; pause/cancel quiescence. |
| [tests/unit/test_command_handlers.py](/Users/peter/code/task-world/tests/unit/test_command_handlers.py) | 1,686 | Run lifecycle; task lifecycle; checklist/grades; approvals/clarification; fan-out; worktree actions. |
| [tests/integration/test_graph_runner_recovery_dispatch.py](/Users/peter/code/task-world/tests/integration/test_graph_runner_recovery_dispatch.py) | 1,684 | Structural checks; authority/staleness; reliable-plan topology; accepted/rejected acknowledgements; replay. |
| [tests/integration/test_event_log_durability.py](/Users/peter/code/task-world/tests/integration/test_event_log_durability.py) | 1,670 | Append/versioning; journal/outbox durability; checkpoints/replay; read-model rebuilding; bounded reads. |
| [tests/integration/test_fan_out.py](/Users/peter/code/task-world/tests/integration/test_fan_out.py) | 1,660 | Expansion; child execution; results/join; retry/reset; parent oversight. |
| [tests/unit/test_codex_server_transport.py](/Users/peter/code/task-world/tests/unit/test_codex_server_transport.py) | 1,644 | Protocol framing; notifications/tools; usage; model/quota discovery; cancellation/transport failure as applicable. |
| [tests/unit/test_projectors.py](/Users/peter/code/task-world/tests/unit/test_projectors.py) | 1,623 | Event families and their serialization/projection contracts; common real-database fixtures. |
| [tests/integration/test_graph_outbox_crash_points.py](/Users/peter/code/task-world/tests/integration/test_graph_outbox_crash_points.py) | 1,565 | Append atomicity; dispatch/retry; crash-point families; restart reconciliation. Preserve the full crash-point matrix. |
| [tests/unit/graph_projection_behavior_cases.py](/Users/peter/code/task-world/tests/unit/graph_projection_behavior_cases.py) | 1,515 | Canonical cases by event family; keep one discoverable complete behavior matrix. |
| [tests/integration/test_api_runs.py](/Users/peter/code/task-world/tests/integration/test_api_runs.py) | 1,484 | Creation/filtering; lifecycle; recovery; activity; step actions; branch/merge operations. |
| [tests/integration/test_graph_submission_quality_gate.py](/Users/peter/code/task-world/tests/integration/test_graph_submission_quality_gate.py) | 1,448 | Contract validation; gate applicability; isolated commands; witness/audit; rejection/retry; cancellation. |
| [tests/integration/test_conditional_steps.py](/Users/peter/code/task-world/tests/integration/test_conditional_steps.py) | 1,448 | Condition evaluation; skip/manual gates; loops; repeat expansion; persistence/recovery. |
| [tests/integration/test_workflow_service.py](/Users/peter/code/task-world/tests/integration/test_workflow_service.py) | 1,445 | Run lifecycle; task lifecycle; checklist/grades; approvals/clarification; fan-out; worktree actions. |
| [tests/unit/test_graph_planner_packet.py](/Users/peter/code/task-world/tests/unit/test_graph_planner_packet.py) | 1,442 | Role packets; contract instructions; context/evidence hydration; truncation; examples. |
| [tests/unit/test_cache_authority_chain.py](/Users/peter/code/task-world/tests/unit/test_cache_authority_chain.py) | 1,345 | Policy compilation; dispatch binding; cache-root authorization; replay/legacy cases. |
| [tests/integration/test_graph_patch_acknowledgement_recovery.py](/Users/peter/code/task-world/tests/integration/test_graph_patch_acknowledgement_recovery.py) | 1,313 | Structural checks; authority/staleness; reliable-plan topology; accepted/rejected acknowledgements; replay. |
| [scripts/codemods/r04_otel_vocab.py](/Users/peter/code/task-world/scripts/codemods/r04_otel_vocab.py) | 1,298 | Vocabulary mapping; syntax transformations; file/CLI orchestration; compatibility cases. Historical codemod: low priority. |
| [tests/unit/test_prune_ops.py](/Users/peter/code/task-world/tests/unit/test_prune_ops.py) | 1,242 | File; hunk; line selection; preview/apply; path/error cases using real repositories. |
| [tests/unit/test_prompt_generation.py](/Users/peter/code/task-world/tests/unit/test_prompt_generation.py) | 1,228 | Role packets; contract instructions; context/evidence hydration; truncation; examples. |
| [tests/unit/test_codex_server_common.py](/Users/peter/code/task-world/tests/unit/test_codex_server_common.py) | 1,221 | Protocol framing; notifications/tools; usage; model/quota discovery; cancellation/transport failure as applicable. |
| [tests/unit/test_successor_amendment_decision.py](/Users/peter/code/task-world/tests/unit/test_successor_amendment_decision.py) | 1,167 | Plan/amendment contracts; topology; authority/staleness; deterministic setup versus paid probe execution where applicable. |
| [scripts/graph_projection_boundary_provenance.py](/Users/peter/code/task-world/scripts/graph_projection_boundary_provenance.py) | 1,147 | Storage reads; import rules; alias/provenance tracking; mutation detection; checker regression cases. |
| [tests/unit/test_graph_submission_gate.py](/Users/peter/code/task-world/tests/unit/test_graph_submission_gate.py) | 1,121 | Contract validation; gate applicability; isolated commands; witness/audit; rejection/retry; cancellation. |
| [tests/unit/test_reliable_plan_evaluation.py](/Users/peter/code/task-world/tests/unit/test_reliable_plan_evaluation.py) | 1,091 | Manifest/contract validation; topology/role semantics; successful qualification; negative cases; evidence/metrics as applicable. |
| [tests/unit/test_reliable_plan_region_constructor.py](/Users/peter/code/task-world/tests/unit/test_reliable_plan_region_constructor.py) | 1,089 | Manifest/contract validation; topology/role semantics; successful qualification; negative cases; evidence/metrics as applicable. |
| [examples/recovery/successor_planner_probe.py](/Users/peter/code/task-world/examples/recovery/successor_planner_probe.py) | 1,084 | Plan/amendment contracts; topology; authority/staleness; deterministic setup versus paid probe execution where applicable. |
| [tests/integration/test_graph_routine_compile.py](/Users/peter/code/task-world/tests/integration/test_graph_routine_compile.py) | 1,065 | Routine snapshots; steps/tasks; fan-out/checks/verifiers; authority and invalid configuration. |
| [tests/unit/test_r04_otel_vocab_codemod.py](/Users/peter/code/task-world/tests/unit/test_r04_otel_vocab_codemod.py) | 1,064 | Vocabulary mapping; syntax transformations; file/CLI orchestration; compatibility cases. Historical codemod: low priority. |
| [tests/unit/test_graph_compiler.py](/Users/peter/code/task-world/tests/unit/test_graph_compiler.py) | 1,029 | Routine snapshots; steps/tasks; fan-out/checks/verifiers; authority and invalid configuration. |
| [tests/unit/test_graph_projection_flexible_json.py](/Users/peter/code/task-world/tests/unit/test_graph_projection_flexible_json.py) | 1,023 | Canonical records; nested flexible JSON; round-trip/replay invariants. Preserve all model-derived coverage. |

Routine YAML and archived research/review documents can also exceed 1,000 lines, but they are not implementation modules. Do not introduce forbidden YAML inheritance just to reduce their size. Keep step contexts short and distinguish generated evidence from authored documentation.
