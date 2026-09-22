# Architecture simplification review — 16 September 2026

The largest opportunity is to give each behavior one owner. Several earlier extractions created wrappers or parallel representations while leaving the original implementation in place. Splitting those files again without removing the indirection would improve navigation but do little to reduce code.

Start with shared task-detail UI, a canonical runner tool catalog, and completing the graph command extraction. Next, separate graph persistence, execution, and presentation by responsibility. Consolidating legacy and graph execution requires a product decision and demonstrated feature parity.

**Implementation plan revised 19 September 2026 for Luna, working one slice per task.** Use [the execution instructions and slice cards](#implementation-slices-for-luna), which replace the original seven broad sequence entries. The architectural recommendations and size inventories below explain the review; they are not additional work to perform during a slice. Lettered rows such as `08a` and `13b` are separate slices. Never interpret their parent heading as one implementation assignment.

The original review was a static inspection on 16 September. Counts and line-number links describe that checkout, not a fresh size audit; locate current symbols before editing. The 19 September revision checked the command registry, tool adapters, store transaction, execution entry points, UI components, test configuration, and import enforcement to ground the slice plan. No application code, database, server state, or Git state was changed. Counts include blank lines and comments. Generated coverage, lockfiles, fixtures/data, documentation, and worktrees are excluded from the source inventory. The auxiliary inventory is structural triage, not an assertion-by-assertion test review. No tests or benchmarks were run for this document revision, and no runtime performance improvement is claimed.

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

Documentation currently says [nine canonical modules](/Users/peter/code/task-world/docs/ARCHITECTURE.md:811), while AGENTS names ten and the source has twelve top-level packages including `artifacts` and `graph_runtime`. The import hook still lists nine. The guide also says the root executor shim was removed, but [that shim exists](/Users/peter/code/task-world/src/orchestrator/executor.py:1). Record these discrepancies before implementation and follow the stricter AGENTS rule for changed code. Reconcile broader documentation/enforcement policy in a separate migration rather than expanding a mechanical extraction into a repository-wide import rewrite.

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

## Implementation slices for Luna

### How to execute one slice

Use the assigned worktree and its current AGENTS.md. Run exactly one numbered card or lettered row, then return a handoff. Follow the order below; a dependency names a required completed slice, not permission to implement it in the same task. All slices depend on `00`; lettered rows run in listed order. If a prerequisite is missing, report it before editing dependent code.

Suggested task prompt: “Implement slice `<ID>` from `docs/reviews/architecture-simplification-2026-09-16.md`. Read its shared instructions through the handoff format, the assigned slice, and the progress file. Complete only that slice, run its checks, update the handoff, and stop. Treat the architectural review and inventories as background.”

Backend paths abbreviated as `graph/...`, `graph_runtime/...`, `runners/...`, or `config/...` are relative to `src/orchestrator/`. Detail component names refer to `ui/src/components/detail/` unless a full path is given. New destination names are internal design choices within the specified owner; existing source paths and test selections must be verified against the current checkout.

1. Read the shared instructions, the assigned card, and the latest handoff. Inspect the named source and tests in the current worktree. Search callers and exports with `rg`, including tests, scripts, examples, and type-only imports. Do not rely on the September line numbers.
2. Write a short move map before editing: current symbols, destination owner, callers to migrate, checks to run. Choose destinations within the current top-level module unless the card explicitly changes ownership. Confirm there is no dependency cycle. Ordinary file naming does not require approval.
3. Run the relevant existing tests before moving code. For schemas, event sequences, bounded responses, or asynchronous lifecycle changes, add missing behavior assertions before the extraction and confirm they pass against the old implementation. Use real injected collaborators and disposable Git/SQLite state; do not add mocks or monkeypatching. Expected values must come from reviewed existing behavior, not from the replacement implementation.
4. Move the implementation, wire production callers to it, and delete the replaced body in the same slice. Keep branch order, await order, error types, payloads, and defaults unchanged. Update the architecture directory map and any AGENTS module entries affected by the move. Avoid renaming unrelated symbols, reformatting whole modules, changing algorithms, or splitting unrelated tests. A discovered behavior bug needs a separate task.
5. Run the card's checks and the applicable completion gate below. Inspect the resulting changes for duplicate owners and unintended deletions. Record any missing/skipped checks accurately; an unexecuted acceptance case is not a pass.
6. Update `docs/reviews/architecture-simplification-2026-09-16-progress.md` in the implementation worktree, creating it in slice `00`. Stop after the handoff; do not start the next slice automatically.

If the named owner has already moved, adapt the paths and record the mapping. If the behavior is already consolidated, verify the acceptance criteria and report a verified no-op. If a slice requires an unplanned schema/version change, broader dependency redesign, or changes to a protected boundary, leave it incomplete and describe the smallest prerequisite. Do not leave a half-wired implementation presented as complete, silently expand scope, or revert someone else's work.

### Constraints shared by every card

- Preserve public imports, routes, command names, tool names/order, JSON field names, schema IDs/versions/hashes, and omission/null behavior. New internal files and exports for moved symbols are allowed; new wire contracts or behavior are outside this refactor. Thin re-exports may preserve public import compatibility. A retained facade must delegate to one implementation and have an identified caller; it must not keep a second implementation.
- Keep `graph` pure, effectful orchestration in `graph_runtime`, provider adaptation in `runners`, and HTTP schemas/presentation in `api`. Read shared graph contracts through `orchestrator.graph`; runtime must not import API response models. Use top-level public imports across modules, even where today's import checker permits more.
- Keep physical graph projection storage access in the five currently approved files. Schema-14 grouped immutable state, canonical record ownership, checkpoint validation, and relationship acceptance stay unchanged. Do not widen the projection boundary or disable its checker.
- `GraphController` remains the production command authority. Event rows, journal outbox, dispatch outbox, and append-time read-model writes retain their transaction boundary. Extracted writers receive the caller's session; they do not open sessions or commit. Preserve separately invoked maintenance transaction boundaries rather than routing maintenance through request-time replay.
- Retain signal-queue lifecycle ownership, authority freshness checks, submission staging/completion witness separation, rejection budgets, and process-external worktree ownership. Cancellation must drain work before ownership is released. Do not substitute an in-memory lock.
- Preserve UI data-loading conditions and full destructive-action modals. Do not introduce eager attempt/log fetching, inline confirmation pairs, or a new state-management framework.
- Use `uv run` for Python. Do not start the live server, touch the live database, change runner selection, run paid model probes, or change execution-mode defaults as part of these slices. Validation uses isolated fixtures. Follow worktree-only Git rules and never bypass hooks.

### Checks and evidence

The test files below are starting points, not proof that every required case already exists. Locate the relevant assertions. Add a regression case only for a contract at risk that lacks coverage. Tests of moved internals should prefer the existing public behavior; do not weaken assertions to accommodate the extraction.

Run Python selections as `uv run pytest --run-slow -n 0 <files>`. For a listed file marked `e2e`, use `uv run pytest --run-slow --run-e2e -n 0 <files>` after checking that its fixtures are isolated and scripted. The default `make test` excludes slow and e2e cases: a green default run does **not** exercise the outbox crash matrix, qualification suite, or runner e2e suite. Never enable all live/paid e2e tests indiscriminately.

Use these check groups in the cards, adding the named feature tests:

| Group | Exact selection or command |
|---|---|
| UI | `npm --prefix ui run test`; `npm --prefix ui run lint`; `npm --prefix ui run typecheck` |
| Tools | `tests/unit/test_codex_server_common.py`, `tests/unit/test_graph_mcp_tools.py`, `tests/unit/test_graph_tool_routing.py`, `tests/unit/test_reliable_plan_tool_exposure.py`, `tests/unit/test_advisory_submission.py`; integration: `tests/integration/test_graph_mcp_dispatcher.py`, `tests/integration/test_graph_mcp_second_runner_smoke.py` |
| Decisions | `tests/unit/test_graph_decisions.py`, `tests/unit/test_decision_schema_consumers.py`, `tests/integration/test_graph_decision_runtime.py`, `tests/integration/test_decision_answer_replay.py` |
| Commands | `tests/unit/test_graph_commands.py`, `tests/unit/test_graph_runner_boundary_commands.py`, `tests/unit/test_graph_public_exports.py`, `tests/integration/test_graph_controller_transactions.py` |
| Reads | `tests/integration/test_graph_api.py`, `tests/integration/test_graph_read_contract_matrix.py`, `tests/integration/test_graph_read_models.py`, `tests/integration/test_graph_node_detail_read_models.py` |
| Writes | `tests/integration/test_graph_event_store.py`, `tests/integration/test_graph_controller_transactions.py`, `tests/integration/test_graph_outbox_durability.py`, `tests/integration/test_graph_outbox_crash_points.py`, `tests/integration/test_graph_runtime_durable_projections.py` |
| Runtime | `tests/unit/test_graph_dispatch_on_output.py`, `tests/integration/test_graph_runner_recovery_dispatch.py`, `tests/integration/test_graph_submission_quality_gate.py`, `tests/integration/test_graph_outbox_crash_points.py`; additionally run `tests/integration/test_graph_runner_e2e.py` with `--run-e2e` |
| Joined | `uv run python examples/recovery/deterministic_lifecycle.py`; `uv run pytest --run-slow -n 0 tests/integration/test_reliable_plan_product_path_qualification.py` (contains `run_reliable_plan_joined_cases` coverage) |

For projection/replay changes, run the full ten-file closure suite from AGENTS.md, including its `--run-slow -n 0` flags, and `uv run python scripts/check_graph_projection_boundaries.py`. This applies to command extraction and checkpoint work as well as edits to the five storage files. Scripted lifecycle success proves infrastructure, not model reliability.

At completion of a Python slice, run Ruff on changed Python files, `uv run pyright`, the projection boundary checker, and the module-import/signal-routing checks on the changed Python paths. The latter commands are `uv run python scripts/check_module_imports.py <paths>` and `uv run python scripts/check_signal_routing.py <paths>`. When committing is part of the task, let the normal commit hooks run the full default suite once; do not run a redundant full suite immediately before committing. Without a commit, use `make test` as the default-suite completion gate. UI slices also require the UI group because commit hooks do not run Vitest. A documentation-only slice needs path/command verification, not application tests.

Record test commands, pass/fail/skip counts, and unresolved failures in the handoff. Missing dependencies or unavailable required checks make the slice unverified; fix the environment within authorized scope or report the blocker. Never suppress failures or equate collection with execution.

### Handoff format

Keep the progress file compact: a status table (`pending`, `in progress`, `complete`, `blocked`) plus one entry per finished/blocked slice. Include the following:

```text
Slice ID and title:
Status and source revision/worktree:
Old owner -> new owner (symbols and paths):
Production callers migrated; old bodies/aliases removed:
Compatibility exports retained, with callers/reason:
Evidence: exact commands, result counts, regression assertions:
Unresolved failures or blocked decisions:
Next slice ID and any path changes it needs:
```

Record source identity only through permitted worktree operations. Mark a slice complete only when its production wiring, deletions, acceptance checks, and handoff are finished. Report code movement separately from net deletion; line count is not an acceptance criterion. Preserve all negative/recovery cases when reorganizing tests.

### 00 — Establish the implementation baseline

**Scope:** Read AGENTS.md, `docs/ARCHITECTURE.md`, `.pre-commit-config.yaml`, `pyproject.toml`, and the three boundary/routing scripts. Create the progress file with the slice IDs below, current owner paths, and any already-completed work. Confirm that required tools and UI dependencies are available. Record the supported import rule and current enforcement gaps.

**Done:** A later fresh-context task can locate its source, tests, predecessor, and constraints without reconstructing this review. No application changes or broad baseline test run are required here; each implementation slice establishes its own focused baseline.

**Do not include:** A repository-wide import rewrite. On 19 September, AGENTS requires public top-level imports, while `check_module_imports.py` recognizes nine modules and permits imports from root-level `.py` files. Record this discrepancy; do not weaken AGENTS to match the checker or silently strengthen the checker and inherit a repository-wide migration.

### 01 — Share exact task-display duplicates

**Scope:** In `TaskDetailCard.tsx` and `InspectorPanel.tsx`, extract `formatAgentRunnerType`, `isScriptAttempt`, `getAgentRunnerDisplayName`, `filenameFromPath`, and `AutoVerifyResults` into shared detail helpers/content. Both shells must use them.

**Done/checks:** Remove both old copies; preserve runner labels, script detection, empty results, pass/fail details, and rendered filenames. Run UI checks. Keep attempt loading, expansion, grades, and fan-out unchanged. Reuse existing behavior coverage; do not add tests that merely check the new import location.

### 02 — Share attempt grades and prompt content

**Depends on:** `01`. **Scope:** Consolidate `AttemptGrades` and `PromptBlock`, then the common presentational portion of `AttemptCard`/`InspectorAttemptCard`. Keep shell navigation, disclosure state, action dialogs, and query enablement in their existing owners. Use explicit typed props for meaningful layout differences; avoid a component with many unrelated mode flags.

**Done/checks:** Both shells render the same fixture grades, prompt text, missing-data states, and auto-verify results. Opening/closing a card still controls its attempt/log requests. Run UI checks; use actual QueryClient/real injected data for any new interaction coverage. Defer a shared data hook if its loading contract differs.

### 03 — Share fan-out content

**Depends on:** `02`. **Scope:** Extract common child status/content from the card and inspector fan-out sections. Keep child selection/navigation and loading in each shell. No API or oversight-policy changes.

**Done/checks:** Preserve empty, loading, failed, and populated child displays and parent-oversight labels. Expanding one child must not fetch all child logs. Remove replaced content bodies; run UI checks.

### 04 — Extract trace accounting

**Scope:** Move pure token accounting and `prepareTrace` from `RunTraceExplorer.tsx` into a local typed module. Keep viewport state, selection, hierarchy, and layout in place.

**Done/checks:** Pin totals and labels for each existing accounting mode, missing metrics, tool use/result pairing, and estimates before the move. Preserve input order and avoid double-counting. Run UI checks. Do not combine this with a timeline or token-accounting redesign.

### 05 — Extract the common dialog frame

**Scope:** Start with `ConfirmDialog.tsx` and `InspectorModal` in `InspectorPanel.tsx`. Extract only shared overlay/focus/Escape/backdrop/scroll behavior. Keep initial-focus choice, pending/dismissal policy, sizes, title, body, and action footer at their callers. Migrate the RunCard revert modal only after these two consumers work.

**Done/checks:** Use UI interaction checks for Cancel/confirm, Escape, backdrop versus content clicks, keyboard focus, and scroll-lock cleanup on unmount. Preserve current pending-action behavior and complete overlay confirmations. Document any pre-existing accessibility defect separately instead of silently redesigning behavior during extraction. Do not migrate every modal in the repository.

### 06 — Extract the RunCard board

**Depends on:** `05`. **Scope:** Move the step/task board content out of `ui/src/components/dashboard/RunCard.tsx`. Leave run selection, summary, contextual actions, and data ownership in RunCard. Reuse task-detail content from `01`–`03` where the current board already uses that path.

**Done/checks:** UI checks, including `StepTimeline.test.tsx`; preserve task selection, collapsed loading, step ordering, and graph/legacy display differences. The extraction must remove the old board body without introducing another full run-state owner.

### 07 — Prove the tool catalog with one tool

**Scope:** Introduce a typed, immutable tool specification under `runners`, using public graph argument contracts and the existing routing/authorization functions. Pilot `create_work_region` through both Codex's dynamic catalog in `runners/agents/codex/common.py` and the actual FastMCP server in `graph_runtime/graph_mcp_tools.py`. Keep `submission.py` as the owner of `submit` schemas. Do not invent a generic plugin registry.

**Done/checks:** Tools group. Capture the old advertised schemas and actual invocation results first. Verify required/extra fields, omitted versus null values, unauthorized tool exposure, and error/result envelopes through both adapters. Remove this tool's duplicated schema/argument construction only after the pilot is wired. Macro argument models alone may omit patch metadata; retain the complete current tool envelope.

### 08a–08m — Migrate the remaining graph tools, one per slice

**Depends on:** `07`, then the preceding row. Each row repeats the pilot procedure: replace that tool's metadata and argument plumbing in both adapters, preserve existing authorization/order and normalization, remove its old copies, and run the Tools group. The acceptance target is the existing contract of each transport, including intentional differences; do not force byte-identical provider schemas.

| Slice | Tool | Additional contract to preserve |
|---|---|---|
| 08a | `create_corrective_region` | Gap-planner role exposure and corrective inputs |
| 08b | `attach_verifier` | Optional verifier configuration |
| 08c | `attach_check` | Check arguments and defaults |
| 08d | `create_gap_planner` | Role and input bindings |
| 08e | `create_join` | Join inputs and ordering |
| 08f | `request_gate` | Gate request payload |
| 08g | `retire_or_supersede` | Retirement versus supersession fields |
| 08h | `construct_reliable_plan_region` | Reliable-plan preflight and required schema fields |
| 08i | `create_discovery_region` | Compatibility authoring surface |
| 08j | `create_plan_verification` | Compatibility authoring surface |
| 08k | `create_successor_planner` | Compatibility authoring surface |
| 08l | `create_effectful_batch` | Compatibility authoring surface |
| 08m | `submit_graph_patch` | Patch wrapping, raw ops/macros, omitted versus explicit null |

For `08h`, also run `tests/unit/test_reliable_plan_region_constructor.py`. Do not expand the exposed tool set while migrating a compatibility tool. The catalog must describe tools; current role/allowlist logic still decides which are available.

### 09 — Finish transport catalog integration

**Depends on:** all `08` rows. **Scope:** Connect the existing canonical `submit` schema to the shared catalog, and consolidate graph grade/clarification metadata where both transports support it. Keep provider-only tools in their adapters. Audit CLI/OpenHands consumers of the shared routing and runner exports; migrate only affected callers.

**Done/checks:** Tools group plus `tests/unit/test_codex_server_parity.py`. Preserve decision-v1, advisory, and legacy submit variants, grade aliases, stop/retry acknowledgements, and tool ordering. No model transport is required. Record any deliberately provider-specific metadata and its owner. Prompt wording/consolidation is deferred; do not change schemas and instructions together.

### 10 — Separate authored decision contracts and schema identity

**Scope:** In `graph/decisions.py`, extract authored answer models and schema/hash functions into a graph-owned contract module. Introduce one explicit immutable family catalog for schema identity/capabilities only. Keep context resolution, compilation, and receipt acceptance unchanged.

**Done/checks:** Decisions group. Before editing, capture literal schema IDs, versions, canonical schema JSON, and hashes for all six current families. Assert unchanged values afterward, including titles, `$defs`, defaults, and union ordering. Preserve public graph exports. Do not regenerate expected hashes from changed models or update versions to make a refactor pass.

### 11a–11f — Separate decision family logic

**Depends on:** `10`, then the preceding row. Move the selected family's context resolution and compilation together into a cohesive graph module, retaining typed signatures and public dispatch entry points. Move shared evidence helpers only when multiple migrated families need them; do not make either the contract module or a family module import the dispatch facade.

| Slice | Family |
|---|---|
| 11a | Discovery brief |
| 11b | Implementation plan |
| 11c | Batch decision |
| 11d | Correction decision |
| 11e | Verification decision |
| 11f | Work result |

**Done/checks for each:** Decisions group and the family's current dedicated tests found by caller search. Preserve evidence resolution, applicability/staleness, rejection order, compiled record identities, and receipt behavior. The facade may dispatch/re-export; it must no longer implement the moved family. Keep explicit typed dispatch where signatures differ; avoid `Callable[..., Any]`. Add Joined checks for `11f` to close the family series.

### 12 — Move command emission primitives

**Scope:** Trace imports of `_commands.py` from `graph/commands/`, `command_models.py`, and the public graph facade. Extract event factory/serialization and shared clock/ID/event types into narrowly named graph modules. Preserve dependency direction: primitive modules must not import the command registry or command-family handlers.

**Done/checks:** Commands group plus projection closure. Preserve serialized events and deterministic ID/clock consumption. Update all callers of moved primitives. Keep handler signatures and command bodies unchanged in this slice; the invocation-context change happens only after bodies have moved.

### 13a–13g — Move real command implementations

**Depends on:** `12`, then the preceding row. Retain `COMMAND_SPECS`, payload models, and `apply_command` validation. For each row, move the actual implementations and their private helper closure to the named family; remove its forwarding functions and obsolete `_commands.py` aliases. Shared helpers get a specific lower-level owner rather than circular calls back to `_commands.py`.

| Slice | Source responsibility | Destination and key cases |
|---|---|---|
| 13a | Lifecycle and heartbeat implementations | `commands/lifecycle.py`; legal/illegal transitions, repeated commands |
| 13b | Seed, schedule, reconcile and repair | `commands/schedule.py`; deterministic ordering, expiry, retries, leases |
| 13c | Join and final-gate evaluation | `commands/records.py` plus named final-gate policy; blockers, acceptance, replay |
| 13d | Agent death/recovery policy used by record handlers | `commands/records.py` plus named recovery policy; retry exhaustion and lease revocation |
| 13e | Callback acknowledgement, submission, appeal, decision and support records | `commands/callbacks.py`; stale/duplicate callbacks and record identity |
| 13f | Gatekeeper/cleanup record handling | Callback/boundary owners already registered for these commands; cleanup evidence and idempotency |
| 13g | Patch application and patch event helpers | `commands/patches.py`; authority, invalid patches, rejection budgets and diagnostic order |

**Done/checks for each:** Commands group plus projection closure; add `tests/unit/test_patch_validator.py` for `13g` and `tests/integration/test_graph_fr14_final_gate_acceptance.py` for `13c`. Compare reviewed deterministic event sequences and replay results, including rejection payloads. Large family moves may retain private helpers with the family; do not also redesign scheduler or final-gate policy. If a row cannot be moved without redesign, record the prerequisite instead of inventing a framework.

### 14a — Finish command ownership

**Depends on:** all `13` rows. **Scope:** Audit remaining `_commands.py` imports, including `commands/boundary.py`. Place residual shared helpers with their real owners, then remove the empty legacy implementation module if no callers require it. Keep handler signatures unchanged.

**Done/checks:** Commands group, projection closure, Joined. The registry is exhaustive over the same commands, and no handler delegates behavior back into `_commands.py`. Search tests/examples before removing compatibility exports. Record any retained public compatibility export and its caller; it must resolve to the new owner.

### 14b — Simplify command invocation plumbing

**Depends on:** `14a`. **Scope:** Replace repeated shared handler arguments with a typed invocation model while preserving command-specific Pydantic payloads and explicit registration. Migrate the registry and handlers together; avoid a temporary second dispatch protocol.

**Done/checks:** Commands group and projection closure. Preserve ID/clock consumption, event order, and all rejection details. `GraphCommandContext`/`PatchCommandContext` retain their authority semantics; the invocation model contains inputs, not cached applicability decisions. Keep public `apply_command` callers compatible.

### 15a — Move graph API schemas

**Scope:** Move graph HTTP request/response models from `api/routers/graph.py` into `api/schemas`, retaining exports used by callers. Keep presenters, route registration, and query behavior in place. Do not move HTTP response models into graph/runtime to resolve an import cycle.

**Done/checks:** Reads group plus `tests/unit/test_graph_api_projection.py`. Compare generated API schemas and response fields/defaults, including invalid-request status codes. No new routes, model renames, validation changes, or persistence changes.

### 15b — Unify region presentation

**Depends on:** `15a`. **Scope:** Extract the exact duplicate region-snapshot mapping from `api/routers/graph.py` and `graph_runtime/store.py` into a pure graph-owned representation function using public projection queries. HTTP response wrapping stays in `api`.

**Done/checks:** Reads group plus `tests/unit/test_graph_api_projection.py`. Both region paths call one mapping implementation and preserve fields, ordering, and truncation metadata. No request-time full replay or projection-storage access outside the existing boundary.

### 16a–16d — Extract bounded presenters by view

**Depends on:** `15b`, then the preceding row. Move one view's API presentation into an API-owned presenter and normalize its existing inputs into that presenter. Migrate production bounded callers and tests before deleting alternate event/projection builders. Keep an offline replay adapter only when caller search demonstrates a use; it should normalize into the same presentation logic.

| Slice | View |
|---|---|
| 16a | Topology and regions |
| 16b | Scheduler, leases and decisions |
| 16c | Node detail and evidence |
| 16d | Health and patch-attempt diagnostics |

**Done/checks for each:** Reads group and the view's focused tests. Preserve SQL/decode/byte budgets, cursor and expected-position behavior, missing/stale read-model errors, and omission indicators. Full runtime checkpoints must never become bounded API snapshots. Do not merge all views into a generic renderer.

### 17a–17d — Extract bounded store readers

**Depends on:** all `16` rows, then the preceding row. Extract each selected query family from `GraphEventStore` into a runtime reader using the injected session and typed results. Keep existing store entry points as thin compatibility methods while needed. Readers must not receive the entire store and access its private fields.

| Slice | Reader family | Extra tests |
|---|---|---|
| 17a | Node-detail summaries and collections | `tests/integration/test_graph_node_detail_read_models.py` |
| 17b | Health and evidence digest | `tests/integration/test_graph_read_contract_matrix.py` |
| 17c | Archival and patch-attempt pages | `tests/unit/test_graph_archival_queries.py` |
| 17d | File-state and authorized artifact references | `tests/integration/test_graph_file_state_report_api.py` |

**Done/checks for each:** Reads group plus the listed tests. Preserve bounded query shape, selected-row/decoded-byte limits, fallback behavior, pagination, run-scoped artifact authorization, and stale-position handling. Verify foreign/unreferenced artifacts remain inaccessible in `17d`. No write/transaction refactor in these rows.

### 18a–18d — Extract maintained read-model writers

**Depends on:** all `17` rows, then the preceding row. Keep `GraphEventStore.append_events` as the explicit transaction coordinator. It must still validate relationships, stage events/outbox, and call writers in the existing order. Extract one family at a time; writer entry points accept the existing session and required typed data. Existing maintenance callers retain their own transaction ownership.

| Slice | Writer family | Additional evidence |
|---|---|---|
| 18a | Event summaries and artifact-reference maintenance | Rollback removes both event and derived/reference rows |
| 18b | Node-detail maintenance | Append and rebuild agree on bounded detail |
| 18c | Runtime checkpoint and bounded snapshot maintenance | Complete checkpoint/tail replay equals full replay; bounded snapshot stays separate |
| 18d | Usage and archival maintenance | Rebuild/append equivalence; retry cannot double-count usage |

**Done/checks for each:** Writes and Reads groups; projection closure for `18c`; add `tests/integration/test_graph_usage_persistence.py` for `18d`. Exercise a failure after derived writes are staged but before commit, using real injected failure collaborators, and verify a fresh session sees no partial events/outbox/read models. Keep the full existing crash-point matrix. Do not change tables, schema versions, outbox protocol, or add commits to writers. The remaining store may legitimately coordinate event persistence; another event-repository wrapper is unnecessary unless it removes an actual duplicate owner.

### 19 — Extract process ownership

**Scope:** Move `RunnerOwnedProcessRegistry` and its process-identity/quiescence helpers out of `graph_runtime/dispatch.py` into a runtime module. Inject its existing interface into dispatch; preserve public exports and cleanup order.

**Done/checks:** Runtime group plus `tests/integration/test_graph_liveness_reconciliation.py`. Cover cancellation while work is active, stale process identity, missing process on restart, and repeated cancellation. No process-local state may cross into API lifecycle ownership. Keep session/submission closures unchanged.

### 20 — Extract check workspace execution

**Depends on:** `19`. **Scope:** Move check worktree preparation, dependency provisioning, command execution, output externalization, and cleanup to a check-execution owner. Preserve existing interfaces to dispatch and submission-gate checks; share low-level helpers only when isolation rules agree.

**Done/checks:** Runtime and Joined groups plus `tests/integration/test_graph_submission_gate_nested_regressions.py`. Preserve timeout/result classification, output limits, workspace identity, and cleanup on failure/cancellation. Do not change package-install policy or run checks in the main checkout.

### 21 — Introduce per-execution state

**Depends on:** `20`. **Scope:** Inventory each mutable closure variable and callback in `_run_agent`: initial value, writer, reader, lifetime, and cancellation behavior. Move execution-local state and callbacks into a typed per-execution session, with injected collaborators. Keep phase ordering and submission/finalization implementations intact.

**Done/checks:** Runtime group. Two executions must not share flags, rejection counters, MCP registrations, or acknowledgements. Preserve late callback rejection and cleanup on all exits. The executor retains task/process ownership; the session must not become a second dispatcher. Do not replace booleans with a new state machine during this move.

### 22 — Extract decision submission orchestration

**Depends on:** `21`. **Scope:** Move only the decision-v1 submission path and decision rejection accounting/receipts out of dispatch. Preserve decoding, current-authority reads, gate invocation, staging, and acknowledgement order. Pass narrow typed dependencies rather than the full executor or private-method callbacks.

**Done/checks:** Runtime and Decisions groups plus `tests/integration/test_decision_recovery_crash_matrix.py`. Cover missing/invalid answer, stale contract/lease/snapshot, duplicate delivery, persisted rejection budget, and a runner failure after staging. No staged record becomes accepted completion. Keep advisory/legacy submission paths unchanged.

### 23 — Extract general and advisory submission

**Depends on:** `22`. **Scope:** Move the remaining general/advisory submission coordinator, retaining separate decoding policies. Reuse orchestration from `22` only where tests demonstrate equivalent semantics. Leave completion witnessing and finalization with their current owner.

**Done/checks:** Runtime and Tools groups plus `tests/unit/test_advisory_submission.py`. Preserve output validation, grade/record treatment, gate failures, retry/stop acknowledgements, duplicate and late callbacks. The executor delegates submissions; it no longer contains a second implementation of either protocol.

### 24 — Extract completion and recovery coordination

**Depends on:** `23`. **Scope:** Move completion witnessing, staged-payload resolution, finalization, and recovery request coordination from dispatch into a runtime completion owner. Reuse the existing baseline/boundary types; do not change the completion contract or collapse staging, witnessing, and finalization.

**Done/checks:** Runtime and Joined groups plus `tests/integration/test_decision_recovery_crash_matrix.py`. Preserve exact snapshot/lease identities, mismatch rejection, restart with a durable witness, corrupt staged payload rejection, and unsuccessful runner return after submission. Re-resolve authority at every existing freshness boundary. Cancellation must still drain before releasing ownership.

### 25a–25c — Extract snapshot and recovery effects

**Depends on:** `24`, then the preceding row. Move the indicated effect implementation behind the existing outbox dispatch path. Keep effect order and idempotency keys unchanged; do not add a parallel recovery scheduler.

| Slice | Effect | Extra tests |
|---|---|---|
| 25a | Snapshot publication | `tests/integration/test_graph_file_state_boundary.py` |
| 25b | Snapshot and managed-snapshot cleanup | `tests/integration/test_graph_managed_snapshot_cleanup.py` |
| 25c | Runner recovery restoration | `tests/integration/test_graph_runner_recovery_dispatch.py` |

**Done/checks for each:** Runtime group plus the listed tests. Exercise retries across side effect versus acknowledgement boundaries. Preserve exact ref identities, compromised-binding guards, ownership, and orphan cleanup. Add Joined checks after `25c`; `_run_agent` should now coordinate named collaborators rather than reimplement their behavior.

### 26 — Extract reliable-plan semantic validation

**Scope:** Move reliable-plan topology and amendment/correction checks from `graph/patch_validator.py` into graph-owned pure policy modules. Keep the patch validator as an explicit ordered coordinator of structural, authority, and semantic validation.

**Done/checks:** `tests/unit/test_patch_validator.py`, `tests/unit/test_reliable_plan_execution_semantics.py`, `tests/unit/test_successor_amendment_decision.py`, and Joined. Pin rejection ordering when several constraints fail. Constructors remain untrusted input producers: retain independent server-side validation and controller authority. No change to accepted topologies or failure diagnostics.

### 27a–27c — Extract reliable-plan constructors

**Depends on:** `26`, then the preceding row. Move constructors from `graph/macros.py` by the family below. Reuse canonical definitions, but keep construction and validation independently exercised. Preserve macro argument models and exported entry points used by the tool catalog.

| Slice | Constructor family |
|---|---|
| 27a | Reliable-plan horizon construction |
| 27b | Amendment and correction construction |
| 27c | Finalization construction |

**Done/checks for each:** `tests/unit/test_graph_macros.py`, `tests/unit/test_reliable_plan_region_constructor.py`, `tests/unit/test_graph_horizon_templates.py`, `tests/unit/test_patch_validator.py`, and Joined. Compare ordered operations, generated identities, authority bindings, and rejection behavior. Do not change planner policy or prompts as part of these moves.

### 28 — Isolate qualification fixtures without losing the production path

**Depends on:** `27c`. **Scope:** Extract disposable Git/SQLite setup and scripted runner construction from `graph_runtime/reliable_plan_scenarios.py` and `joined_reliable_plan_driver.py`. Keep runtime-needed fixtures under `graph_runtime`, not `tests`. Leave scenario manifests, case outcomes, grant issuance, and API invocation intact.

**Done/checks:** Joined plus `tests/unit/test_reliable_plan_evaluation.py`. Preserve public `run_reliable_plan_joined_cases`, all registered case identities, real GraphRunDriver/controller/dispatcher traversal, qualification identity binding, and one-use grant consumption. Returning cached success or moving qualification out of the server path fails this slice. Further scenario-family splitting is deferred.

### 29 — Remove the config-to-graph path-validation dependency

**Scope:** Trace `canonical_authority_pattern` from `graph/cache_authority.py` and the local import in `config/models.py`. Move the pure pattern validator and only its required pure helpers to a config-owned validation module, export it through `orchestrator.config`, and retain the graph compatibility export. Confirm the config facade can expose it without an eager import cycle before wiring graph callers. Keep cache-authority policy types, hashing, and matching in graph.

**Done/checks:** `tests/unit/test_config_models.py`, `tests/unit/test_cache_authority.py`, `tests/unit/test_cache_authority_chain.py`, and `tests/unit/test_graph_file_state.py`, plus module-import and graph boundary checks. Accepted patterns, rejection messages, and policy hashes remain unchanged. Update the architecture directory map for the actual move. If the config facade requires broader initialization changes, record that prerequisite rather than introducing a new top-level package. DB/workflow registration, envfile wiring, and broad facade pruning are separate designs, outside this slice.

### 30 — Prepare the legacy-engine decision; do not retire it

**Scope:** Produce a sourced parity matrix for conditional/repeated steps, manual gates, scripts, fan-out/oversight, clarifications, recovery, worktree operations, completion/merge actions, and REST/MCP callers. For each, name legacy and graph owners, existing tests, gaps, and supported historical resume/readback behavior. Distinguish demonstrated parity from an assertion based only on similar code.

**Done:** A separate decision document recommends either retaining both engines or a staged retirement contract, with the concrete evidence needed before changing new-run routing. This is a documentation slice. Do not change execution defaults, auto-select a runner, delete legacy execution, or remove historical readback. Implementation of a product decision needs its own approved slices.

### Deferred work and series completion

After these slices, audit the recommendations against the new source and record which goals were met, which compatibility facades remain, and which follow-ups are still useful. Completing this series does not require every file in the inventories to fall below 1,000 lines.

The following need separate scoped plans: consolidating graph/runner prompt wording; splitting projection storage/reducers beyond the current five-file boundary; broad import-enforcement changes and facade pruning; DB/workflow and envfile dependency inversion; legacy-engine consolidation; remaining API/store view families; broad compiler/model or test-suite reorganization. The inventories are candidate boundaries, not automatic assignments. Extract tests alongside a production responsibility only when it improves ownership; preserve collected cases and joined recovery coverage.

Measure net implementation lines and the number of independent behavior owners. A file move can improve navigation without deleting code. The strongest completion evidence is that production callers use one owner, the old body is gone, and the relevant behavior checks still execute and pass.

## Oversized tests and auxiliary code

The September inventory contains a 12,562-line command test file. When splitting it alongside the associated production work, use the same public command families. Keep scenario setup explicit and centralize only repeated fixture construction. Do not replace independently understandable cases with a generic scenario DSL.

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
