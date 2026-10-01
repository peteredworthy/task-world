# Architecture recovery — 1 October 2026

The strongest remaining source of regression risk is an incomplete change in what familiar objects and identifiers mean. A `Run` loaded from persistence no longer contains task execution state, but several live readers still expect it to. An Agent has a stable database ID, yet compiled runs bind its mutable name. Task ownership uses a compound string that does not uniquely encode every accepted configuration. Model-profile settings remain editable while ordinary graph dispatch follows a different model-selection path.

These are specific boundaries at which a locally sensible change can alter unrelated behavior. This recovery found three reproducible discrepancies and a fourth configuration-path mismatch supported by source. It did not establish the frequency or sole historical cause of the user's regressions. Much of the September recovery has since been implemented; those old defects must not be treated as current.

## Scope, source binding, and evidence

The inspected checkout is `/Users/peter/code/task-world`. Its recorded HEAD is `4dc9a8e241c5d3001e23210d4079ffa34fdd65bc`, “Merge validated architecture recovery into main.” Findings bind to source hashes in the saved manifests, not an assumption that HEAD and working files are identical. No application source, tests, production database, running service, or Git branch was modified by this pass. New analysis tools, evidence, and this report are the deliverables.

Evidence terms used below:

| Term | Meaning |
| --- | --- |
| OBSERVED | Source, registration, an executed probe, or attributed history directly establishes the fact. |
| DERIVED | A consequence follows from observed structure; it may not have been reproduced as a user failure. |
| LIKELY INTENT | Documentation or tests support a meaning that execution alone cannot establish. |
| CONTRADICTED | Two sources or live surfaces imply incompatible meanings. |
| ORPHANED | Implementation has no identified production caller after registration and dynamic-entry checks. External consumers can remain unknown. |
| UNKNOWN | Evidence does not settle the question. |

The earlier September 27 indexer and September 29 analysis were reused and refreshed. The refresh covers 311 production Python modules, 416 Python files under `tests`, 31 analysis/check scripts, and 191 TypeScript/TSX files under `ui/src`. It records definitions, inheritance, imports, lexical call targets, constructor candidates, schema fields and ID candidates, parameter uses, SQL candidates, attribute writes, comparisons, configuration branches, dependency injection, framework registrations, and test-symbol relationships. Routines and documents were inspected selectively; vendor code, other worktrees, generated bundles, and historical evidence scripts are outside these counts.

The static graph is deliberately incomplete: imports do not prove execution; callbacks, instance dispatch, local aliases, reflection, and framework wiring prevent a complete function-call graph. The 31,961 resolved lexical call candidates and 10,699 test-to-production call candidates are query aids, not execution coverage. Configuration and conditional branches are retained as possibilities rather than assumed to run.

Fresh executable evidence:

| Check | Result | What it establishes |
| --- | --- | --- |
| Framework registration probe | 86 HTTP API routes, one WebSocket route, one MCP mount; 33 CLI command/group entries | Actual registration with explicit configuration; no lifespan or live database. |
| Completed graph/readback probe | Real SQLite, disposable Git repository, production compiler/driver/dispatcher/finalizer, two scripted runner executions; all five reads returned HTTP 200 | Detail, trace, digest, activity, and graph disagree as described in F01. No model-reliability claim. |
| Agent binding/identity probe | Actual Agent POST/PUT, real SQLite, compiler, prompt lookup, and controller seeding | Rename loses old-name prompt lookup; both region-collision examples persist. |
| Focused suite | 27 passed | Identity, retry ownership, route isolation, completion witness, owned Codex process, and ASGI MCP regression cases. |
| Digest tests | 19 passed | Presenter and API cases pass despite the separate reproduced summary mismatch. |
| Real CLI/TCP MCP case | 1 passed | A local subprocess reaches a scoped MCP endpoint on a nondefault localhost port and exits. Initial attempt was blocked by sandbox socket permissions; the permitted rerun passed. |

That is **47 distinct selected tests passed**, not the full repository gate. No paid transport, browser interaction, Docker execution, normal server startup/restart, or live-run cleanup was performed. Probes describe the current discrepancy; they are not acceptance tests asserting that a defect should remain.

Evidence files: [readback probe](analysis/readback-probe.json), [independent readback review](analysis/readback-independent-review.json), [agent and region probe](analysis/agent-binding-probe.json), [entry points](analysis/entrypoints.json), [focused test log](analysis/focused-tests.log), [digest/network first attempt](analysis/boundary-tests.log), [successful network rerun](analysis/network-test.log). The [analysis guide](analysis/README.md) explains cached indexes and reproduction.

## Architecture the source currently implements

```mermaid
flowchart TD
  UI[React UI] --> API[FastAPI routes]
  CLI[Click commands] --> SERVICE[Graph lifecycle service]
  API --> SERVICE
  SERVICE --> SIGNAL[Durable signals and accepted obligations]
  SIGNAL --> CONSUMER[Signal consumer and graph driver]
  CONSUMER --> CTRL[Graph controller]
  CTRL --> KERNEL[Pure graph command policy]
  KERNEL --> EVENTS[SQL canonical events and transactional outbox]
  EVENTS --> EXEC[Dispatcher and selected runner]
  EXEC --> SUBMIT[Submission staging, close and completion witness]
  SUBMIT --> CTRL
  EVENTS --> VIEWS[Immutable projection and maintained read models]
  VIEWS --> API
  EVENTS --> JOURNAL[Secondary JSONL journal]
  CONSUMER --> FINAL[Accepted-tree finalization receipt]
  FINAL --> EVENTS
```

The selectable execution backends are OpenHands local/Docker, CLI subprocess, and Codex Server. REST and MCP are interaction surfaces. Agent configurations and runners are different concepts. The graph compiler turns an embedded routine into nodes, task regions, records, and execution contracts. Dynamic decisions can create subsequent work. The selected runner executes in a run worktree.

The current owners are separable even when their files import each other:

| Responsibility | Current owner and contract |
| --- | --- |
| Routine/run construction | `state.factory`, `workflow.run_lifecycle`, shared `WorkflowService` persistence, and graph seeding. Persisted graph runs do not hydrate legacy step/task rows. |
| Applied graph mutation | `GraphController` plus pure handlers in `graph.commands`; events and required outbox effects are accepted transactionally. |
| Requested lifecycle change | `GraphRunLifecycleService` enqueues a signal. Acceptance, physical quiescence, application, and readback are different stages. HTTP acceptance does not mean the operation has finished. |
| Signal obligations | `GraphLifecycleSignalAcceptor` records identified obligations with signal acknowledgement; `SignalConsumer` applies or blocks them and arms the driver. |
| Dispatch and submission | `GraphDispatchExecutor` composes runner, worktree, receipt, and completion collaborators. Decision, general, and advisory submissions have different required semantics. The decision adapter now receives explicit typed dependencies. |
| Completion | Staging a callback is insufficient. Close delivery, completion witness, frozen submission/file state, and required effects constrain finalization. `GraphRunFinalizer` records the accepted tree. |
| Read authority | Graph events/projection and maintained views supply lifecycle, progress, and topology. `RunModel` supplies run metadata and retained compatibility information. F01 identifies readers that still mix those roles. |
| Durability | SQL events are canonical during normal writes. JSONL is secondary output and a guarded empty-database bootstrap input. ORM queries, raw lock SQL, and bootstrap inserts serve different purposes. |
| Operational retirement | An explicit approved legacy-ID policy filters operational visibility without deleting canonical history. It is distinct from a run-deletion tombstone. |
| Startup/background work | App lifespan starts signal consumption/recovery, re-arms graph runs, maintains archival views, and performs guarded worktree cleanup. Maintenance mode changes which work may run. |

The topology is graph-first, with retained metadata, event types, and compatibility readers. It is not two interchangeable live execution engines. Reintroducing old `WorkflowService` start/submit/task mutation behavior would bypass the current acceptance and ownership contracts.

### Production reachability

| Classification | Code/path | Evidence and caveat |
| --- | --- | --- |
| LIVE | React `App` → dashboard/run detail → `useApi` → registered run/graph APIs | Actual route registration plus UI imports/actions. Trace remains mounted in the history page. |
| LIVE | Lifecycle service → signals → consumer/driver → controller/dispatcher | Constructor injection and accepted-obligation handling verified in source; deterministic readback probe executes the graph path. |
| LIVE | Runner factory registry and `ToolDetector` | Construction and availability are distinct live responsibilities; the old spare detector registry is gone. |
| LIVE VIA SPECIAL CASE | `cli.server_log_collector` | Spawned by module name from `server_supervisor.py:1416`; static import traversal misses it. |
| LIVE VIA SPECIAL CASE | Empty-DB JSONL bootstrap; maintenance discard; historical failed-run explanation; reliable-plan model assignment | Explicit guards and distinct contracts. None is a generic alternative to normal execution. |
| TEST ONLY / external usage UNKNOWN | `config.loader` and `db.models` compatibility import paths | Re-export current implementations; no independent business rules. The latter has direct test consumers. |
| ORPHANED from production; TEST ONLY usage | `errors.ErrorCode` / `OrchestratorError` | Two test modules exercise them; no production import/handler was found. F07. |
| ORPHANED candidate | `api.schemas.steps` | No production import or schema registration found. External direct imports are unknown. |
| ORPHANED execution helper, live settings surface | `resolve_model_for_profile` | Re-exported and tested, but no production call was found. Model-profile CRUD is live. F04. |
| UNKNOWN | Unresolved dynamic symbol calls, external consumers of compatibility imports, untested runner/environment combinations | Absence from the lexical graph is not a dead-code verdict. |

The API/CLI potential-import closure reaches 306 of 311 production modules. The five outside it are the log collector, two compatibility shims, `api.schemas.steps`, and `errors`. Manual classification above prevents the false conclusion that all five are dead. Import-reachable modules can still contain unused symbols, as the model-profile helper demonstrates.

## Significant findings

### F01 — Graph detail and legacy-shaped readers disagree about completed work

**Category:** Hydration Boundary Confusion.

**Scope:** STABILITY BLOCKER.

**Confidence:** HIGH.

**Status:** CONTRADICTED. The mismatch and its source chain are observed; desired trace presentation remains a product-contract question.

**Concept:** A run's task structure, executions, and public history.

**Observed symptom:** A completed run shows an accepted task in run detail, while its history trace says no attempts have been recorded. API consumers receive zero step/task counts in the evidence digest. Activity-event title enrichment also lacks graph task titles.

**Detection evidence:** [run_model_to_domain](/Users/peter/code/task-world/src/orchestrator/db/access/repositories.py:128) explicitly constructs `steps=[]`. [Graph detail assembly](/Users/peter/code/task-world/src/orchestrator/api/routers/runs.py:550) separately loads graph summaries, then reconstructs task rows from the embedded routine. [The trace endpoint](/Users/peter/code/task-world/src/orchestrator/api/routers/runs.py:873) still passes the repository `Run` to [run_to_trace_response](/Users/peter/code/task-world/src/orchestrator/api/presenters/runs.py:300), which traverses `run.steps`. [Digest summary](/Users/peter/code/task-world/src/orchestrator/api/presenters/evidence_digest.py:465) counts the same empty collection. Both activity transports build lookup maps from it at `runs.py:1179` and `:1260`.

The fresh completed-run probe records one detail step/task, `step-1/task-1=accepted`, and **two `runner_execution_finalized` events**, but `trace.attempts=[]` and digest counts `0/0`. [RunDetail](/Users/peter/code/task-world/ui/src/components/dashboard/RunDetail.tsx:709) mounts the trace, whose [empty state](/Users/peter/code/task-world/ui/src/components/detail/RunTraceExplorer.tsx:642) says “No attempts have been recorded for this run yet.” Digest counts are API-visible; the current digest component does not display those counts. Zero token totals in this scripted probe are not evidence of lost usage: it produces no usage facts.

**Why this creates regressions:** Changing the persistence object without changing all its consumers preserved the type but changed its meaning. Restoring legacy hydration to repair the trace could reintroduce competing task state and break graph authority. Updating only detail leaves sibling readers silently wrong. Presenter tests construct full `Run.steps` fixtures that persistence no longer returns: `test_run_evidence_digest_presenter.py:179` asserts counts on such a fixture. The graph observability integration test at `test_graph_default_carrier.py:501` never asks for trace/digest parity. The 19 selected digest tests passed while the independent discrepancy remained.

**Affected live paths:** Run detail; history trace; `/evidence-digest`; paginated activity and SSE activity. There are four legacy-shaped route consumers across three reader families, beside graph-owned detail assembly.

**Competing or ghost paths:** The legacy-shaped trace is still live. The old hydrated `Run` shape survives in constructors/tests. The removed task-row execution engine is not a valid repair target.

**Load-bearing assessment:** Accidentalness HIGH: the retained data shape suggests state that the persistence mapper intentionally omits. Dependency HIGH: several registered readers consume it. Behavioral sensitivity HIGH: “empty,” “not hydrated,” and “not supported” currently collapse into the same representation.

**Resolution gap:** CONTRACT GAP. The source establishes the inconsistency; it does not decide how graph worker/verifier executions should map to the retained trace's “attempt” abstraction.

**Minimal human question:** Should a completed graph run's History show its worker and verifier executions as attempts, or explicitly say that this trace view is unavailable for graph runs?

**Automatable:** PARTIAL. Cross-endpoint parity and unavailable-state counterexamples are mechanical once the presentation contract is chosen. Digest count inconsistency is already demonstrated.

### F02 — Renaming an Agent invalidates an existing run's prompt binding

**Category:** Identity Drift Risk.

**Scope:** STABILITY BLOCKER.

**Confidence:** HIGH.

**Status:** OBSERVED. API rename and prompt lookup were executed; the omitted prompt prefix is derived from the inspected dispatch branch.

**Concept:** Named Agent configuration versus the identity embedded in a routine/run.

**Observed symptom:** A harmless-looking name edit changes the instructions available to an already compiled task. Missing-name resolution warns in logs and continues without the configured system prompt.

**Detection evidence:** [AgentService.update_agent](/Users/peter/code/task-world/src/orchestrator/runners/profiles/service.py:144) permits renaming a stable-ID row. [Compiler payload](/Users/peter/code/task-world/src/orchestrator/graph/compiler.py:744) stores the selected agent name. [get_agent_system_prompt](/Users/peter/code/task-world/src/orchestrator/runners/profiles/resolution.py:58) looks up the current name and returns `None` on absence. [Dispatch assembly](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:1065) calls it; [prompt construction](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:3961) adds the prefix only when present.

The real API/SQLite probe creates `DesignAgent`, compiles a node referring to it, and renames it to `RenamedDesignAgent`. The database ID stays the same. Old-name lookup changes from the exact configured prompt to `null`; new-name lookup still finds it. No model was executed, and the probe does not claim a changed model selection.

**Why this creates regressions:** Routine versioning freezes the name string, not the named configuration. Settings changes can therefore alter execution instructions outside the routine diff. CRUD tests of the renamed row and compile tests of the captured string can both pass while their combination fails.

**Affected live paths:** Agent settings POST/PUT; graph compilation; initial dispatch and subsequent dispatches that hydrate the same old name.

**Competing or ghost paths:** API CRUD identifies the agent by stable ID; routine and graph payloads identify it by mutable name. Neither representation is intrinsically interchangeable with the other.

**Resolution gap:** IDENTITY GAP and CONTRACT GAP. Establish rename continuity and whether created runs use frozen instructions or current configuration.

**Minimal human question:** When an agent is renamed, should routines and runs already referring to it keep using that agent's instructions?

**Automatable:** PARTIAL. The broken binding is reproducible; migration and snapshot behavior depend on that answer.

### F03 — Accepted task identities are not uniquely encoded as region IDs

**Category:** Identity Drift Risk.

**Scope:** STABILITY BLOCKER.

**Confidence:** HIGH.

**Status:** OBSERVED. Schema/compiler/controller acceptance was executed; downstream conflation is derived for consumers keyed only by region.

**Concept:** Step-local task identity and graph task ownership.

**Observed symptom:** Two distinct task definitions can enter the graph with different worker-node IDs but the same ownership key. Progress and task-detail selection then lack enough information in that key to distinguish them.

**Detection evidence:** [TaskConfig.id](/Users/peter/code/task-world/src/orchestrator/config/models.py:273) and [StepConfig.id](/Users/peter/code/task-world/src/orchestrator/config/models.py:479) are unconstrained strings. [The compiler](/Users/peter/code/task-world/src/orchestrator/graph/compiler.py:1317) forms a region with `f"{step.id}/{task.id}"`. The probe validates and compiles `(step='a/b', task='c')` and `(step='a', task='b/c')` into the same `a/b/c`, then persists the seed through the real controller at position 11. Two `dup` tasks in step `s` also persist, at position 10, with region `s/dup` despite distinct node IDs. [graph_step_summaries](/Users/peter/code/task-world/src/orchestrator/api/presenters/graph_steps.py:69) and [useTask](/Users/peter/code/task-world/ui/src/hooks/useApi.ts:456) use region identity. Execution of both colliding tasks and browser behavior were not tested.

**Why this creates regressions:** Callers assume the tuple-to-string conversion is one-to-one, but accepted inputs violate that assumption. Correctly adding step scope fixed repeated short task IDs across normal steps; it did not make the compound representation lossless. Another caller can copy the apparently canonical format and inherit the ambiguity.

**Affected live paths:** Routine validation → production compiler → controller seeding → graph region/progress/readback. The probe uses the public seeding boundary rather than an HTTP run-creation request.

**Competing or ghost paths:** Distinct node IDs retain separation; region-keyed task state does not. These are different identities, not alternative spellings of one ID.

**Resolution gap:** IDENTITY GAP and INVARIANT GAP. Define valid ID characters and uniqueness within a step before choosing rejection, encoding, or migration behavior.

**Minimal human question:** May a step contain two tasks with the same ID, and may step or task IDs contain `/`?

**Automatable:** PARTIAL. Acceptance and collision checks are mechanical; existing routine compatibility needs the product rule.

### F04 — Editable model profiles are disconnected from ordinary graph runner selection

**Category:** Competing Paths.

**Scope:** STABILITY BLOCKER.

**Confidence:** HIGH. Intended precedence is less certain than source reachability.

**Status:** CONTRADICTED. Documented profile resolution and the ordinary graph factory have different behavior.

**Concept:** Agent profile, task profile, runner model defaults, and explicit model assignments.

**Observed symptom:** A developer can repair or test profile resolution without changing the ordinary graph runner's model. A user can edit profile settings through live APIs although that path has no identified read in ordinary dispatch.

**Detection evidence:** [Profile default routes](/Users/peter/code/task-world/src/orchestrator/api/routers/runners.py:222) read/write the mapping. [resolve_model_for_profile](/Users/peter/code/task-world/src/orchestrator/runners/detection/profile_resolution.py:6) implements the documented fallback chain and is re-exported, but the refreshed source search finds no production call. Agent `model_profile` is stored by its service; graph prompt lookup selects only the prompt. The compiler records `TaskConfig.profile`. [StaticGraphAgentFactory.create_runner](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:1509) copies the run's runner configuration and changes its model only for a validated reliable-plan assignment.

The agent probe distinguishes a stored Agent profile of `designer` from a task profile of `architect`. Its call to the profile helper demonstrates helper semantics only; it does not demonstrate runtime model choice. The factory source is the evidence for the ordinary path. No paid or live model test was run.

**Why this creates regressions:** The settings surface, reusable resolver, and production construction path can evolve independently. Reconnecting the resolver indiscriminately could override sealed reliable-plan assignments, which have a separate authority and validation contract. Treating the tested helper as the live architecture would conceal both omissions and required exceptions.

**Affected live paths:** Agent/profile settings; routine compilation; ordinary `StaticGraphAgentFactory` construction; reliable-plan dispatch through its separate assignment branch.

**Competing or ghost paths:** Profile resolver is an unused production-call candidate; runner-config selection and reliable-plan assignment are live. Their plurality is partly use-case-specific, with the ordinary profile wiring gap unresolved.

**Resolution gap:** BEHAVIOR GAP and OWNERSHIP GAP. Establish ordinary task/Agent/run-model precedence while retaining authoritative reliable-plan assignments. Existing guidance already states that runner profile defaults should participate.

**Minimal human question:** When a task and its named agent specify different profiles, which should choose the model for that task?

**Automatable:** PARTIAL. Reachability and exact resulting runner configuration can be tested without invoking a model after precedence is settled.

### F05 — Current contributor guidance still directs work toward retired paths

**Category:** Architectural Lineage.

**Scope:** LATENT RISK.

**Confidence:** HIGH. Future regression impact is inferred from the contradictory guidance.

**Status:** CONTRADICTED.

**Concept:** How a developer locates the owner of behavior and its verification command.

**Observed symptom:** Following the documented map can lead to an absent module, an obsolete task endpoint, or a named test target containing files that no longer exist.

**Detection evidence:** `AGENTS.md:194` names `src/orchestrator/agents/resolution.py`; the current owner is `runners/profiles/resolution.py`. `AGENTS.md:155` gives the old profile-resolution location. `AGENTS.md:358` describes a `run_legacy_lifecycle` helper absent from the current example. Its debugging instructions still suggest the retired `/api/runs/{id}/tasks` read. `docs/ARCHITECTURE.md:1324` labels `WorkflowService` “Core workflow logic,” although its current docstring says shared persistence/worktree operations. Four unique test paths referenced by Make's specialized Codex targets are absent, including `test_executor_codex.py` and `test_codex_server_remote.py`; [tooling-references.json](analysis/tooling-references.json) records all four. `make test` does not use those obsolete lists.

**Why this creates regressions:** Names and tests can make a retired architecture look current. Restoring an old executor or task writer to satisfy an obsolete command could bypass graph lifecycle acceptance, completion receipts, and scoped runner behavior accumulated later. No evidence here shows that such resurrection has already occurred.

**Affected live paths:** Contributor navigation and specialized Codex validation commands; the default gate remains separate.

**Competing or ghost paths:** Historical documentation and deleted executor/remote-runner test names beside current graph execution. Compatibility shims are not separate engines.

**Resolution gap:** NONE / MECHANICAL for broken paths and commands. Historical documents may intentionally remain archives; the distinction from current guidance needs to be explicit.

**Minimal human question:** None required to identify the current owner or repair broken current references.

**Automatable:** YES for reference validation; semantic documentation still requires review. No documentation cleanup was performed in this recovery pass.

### F06 — Restart cleanup has a weaker exit postcondition than normal Codex shutdown

**Category:** Hidden Contract Load.-

**Scope:** LATENT RISK.

**Confidence:** MEDIUM. Source behavior is directly observed; practical race impact is unverified.

**Status:** OBSERVED. Signal-versus-wait behavior is visible in source; possible premature handoff is derived. No surviving-writer race was reproduced.

**Concept:** “The previous writer is gone” before snapshot/recovery work proceeds.

**Observed symptom:** A caller may interpret successful cleanup as proof of process exit even though one branch only establishes that an exact-identity kill signal was sent.

**Detection evidence:** [Codex transport close](/Users/peter/code/task-world/src/orchestrator/runners/agents/codex/agent.py:457) waits, escalates, and joins the owned root; its new real-process tests passed in the selected suite. [Restart cleanup](/Users/peter/code/task-world/src/orchestrator/graph_runtime/dispatch.py:2553) drains local ownership, then at `:2605` signals a reported live identity and returns without a post-signal exit observation. [signal_exact_runner_process](/Users/peter/code/task-world/src/orchestrator/graph_runtime/process_ownership.py:101) performs terminate/kill only. Its preliminary boolean liveness helper returns false when identity cannot be read; the adjacent tri-state observer can distinguish UNKNOWN. `runner_recovery.py:98` awaits cleanup before continuing. The real recovery test at `test_graph_post_exit_process_ownership.py:364` separately waits for the root after calling cleanup, so it does not establish that cleanup itself provides the join postcondition.

**Why this creates regressions:** The same conceptual handoff has different observable guarantees across local shutdown and restart recovery. A refactor that trusts the helper's name can shorten a safety boundary. PID identity matching is intentional and must remain; changing it to PID-only cleanup would introduce a different error.

**Affected live paths:** Restart recovery; runner-close redelivery; completion/recovery collaborators receiving `ensure_previous_writer_gone`.

**Competing or ghost paths:** Local task drainage, Codex owned-root joining, and persisted exact-root signaling are all live, use-case-specific paths. Detached descendants are explicitly outside the current owned-root contract, not a newly discovered failure of Codex root shutdown.

**Resolution gap:** CONTRACT GAP and INVARIANT GAP. A direct postcondition test is missing for restart helper return, including uninspectable identity. Tree-wide writer containment is a separate, currently unsupported guarantee.

**Minimal human question:** Must restart recovery wait until the previously reported runner process is confirmed gone before it reuses that worktree?

**Automatable:** PARTIAL. The reported-root postcondition is mechanically testable; broader descendant ownership would require a distinct contract.

### F07 — A tested “central error system” is not wired into production

**Category:** Ghost Path Overlap.

**Scope:** LATENT RISK.

**Confidence:** HIGH. External consumers are outside the inspected entry points.

**Status:** ORPHANED. This applies to production reachability; TEST ONLY consumers are observed and external imports remain UNKNOWN.

**Concept:** Domain exceptions and HTTP error contracts.

**Observed symptom:** A future change can adopt the apparently canonical error abstraction and lose existing HTTP status/payload behavior, despite tests for that abstraction passing.

**Detection evidence:** [errors.py](/Users/peter/code/task-world/src/orchestrator/errors.py:1) calls itself a unified error system and describes current domain errors as backward compatibility. No production import was found. Two test modules exercise it; [the integration example](/Users/peter/code/task-world/tests/unit/test_error_integration_example.py:128) defines a hypothetical HTTP mapper inside the test. [Actual error registration](/Users/peter/code/task-world/src/orchestrator/api/errors.py:43) handles specific domain exception classes, including graph read-model errors. The fresh app-registration probe confirms `OrchestratorError` is not registered.

**Why this creates regressions:** Wrapping a currently recognized domain exception in the unused base class changes its type at the handler boundary. The test-only mapper would not run, and its generic error vocabulary does not carry all newer domain-specific response contracts. This is a concrete bypass risk, not proof of a previous mass reversion.

**Affected live paths:** None currently originate from this error module. Risk applies if API/runner/workflow code begins using it as a replacement for registered domain exceptions.

**Competing or ghost paths:** Live typed exception handlers versus the unused generalized error hierarchy. Cleaner naming is not evidence of canonical ownership.

**Resolution gap:** HISTORICAL-INTENT GAP. Repository evidence does not establish whether the common hierarchy was an abandoned proposal or an intended future interface.

**Minimal human question:** Was the common error format intended to replace the API's current errors, or was it only an experiment?

**Automatable:** PARTIAL. Reachability and handler differences are mechanical; replacement intent is unknown. Deletion is not recommended by this report.

### F08 — Similar terminal-state predicates have different required meanings

**Category:** Contradictory Needs Hidden Behind Shared Code.

**Scope:** LATENT RISK.

**Confidence:** HIGH.

**Status:** OBSERVED. Repeated sets are visible in source; operation-specific differences are LIKELY INTENT supported by separate guards/tests. No inconsistent full terminal set was found in this sample.

**Concept:** Closed runs, completed nodes, admissible late evidence, and unusable output sources.

**Observed symptom:** Consolidating every set named “terminal” into one helper can break valid late callbacks or treat completed output as unusable. Conversely, adding a new terminal state requires finding multiple literals.

**Detection evidence:** Full run-terminal sets align at `graph/commands/lifecycle.py:58`, `graph_runtime/recovery.py:27`, and `graph_runtime/store.py:4365`. The callback set at `graph/callbacks.py:63` omits `completed`; later callback guards separately permit non-mutating evidence. Decision admission at `graph/commands/callbacks.py:2137` includes `completed`. Full node-terminal sets agree across callbacks, projection retirement, scheduling, prompts, and blocker helpers. The dead-source set in `graph/projections.py:4097` intentionally excludes `completed`. [Lifecycle evidence](analysis/lifecycle-evidence.json) records the comparison.

**Why this creates regressions:** Textual similarity conceals different questions: “may mutate,” “may report evidence,” “can be scheduled,” and “may supply output.” Shared implementation would be unsafe unless those contracts are preserved. Repeated identical full sets create drift exposure but are not proof that the current rules disagree.

**Affected live paths:** Command admission, callback admission, recovery, snapshot/checkpoint reading, node scheduling, prompt generation, and blocker derivation.

**Competing or ghost paths:** All inspected paths are live. No ghost predicate is inferred from its being operation-specific.

**Resolution gap:** NONE / MECHANICAL for preserving the currently observed membership; CONTRACT GAP only when introducing a new state or trying to unify meanings.

**Minimal human question:** None needed for current behavior. A future new state must specify whether it can still accept evidence and supply outputs.

**Automatable:** YES for a named semantic matrix and drift checks; automatic consolidation is not justified.

### F09 — Broad objects are common, but an identity-only replacement is not established

**Category:** Missing Reference Objects / Object Drag.

**Scope:** ENHANCEMENT.

**Confidence:** MEDIUM. Counts are direct syntax evidence; the benefit of a general reference abstraction remains unknown.

**Status:** DERIVED.

**Concept:** `Run`, `RunModel`, `GraphProjection`, and artifact routing.

**Observed symptom:** A small change to a central object type can touch many signatures. That alone does not establish needless hydration or runtime coupling.

**Detection evidence:** Exact annotated production parameter sites: `Run` 22, `RunModel` 2, `GraphProjection` 400, `ExecutionAttemptValue` 2. Five `Run` sites directly read only identity/routing fields (`id`, `repo_name`, `worktree_path`), but three of those forward the full object. The only direct `id`-only site, `_graph_run_to_response`, forwards the object to a presenter that reads substantial state. Of 400 projection sites, 244 have no direct attribute read and 296 pass the projection to another function; these groups overlap. Query-helper access is not identity-only use.

[ArtifactRootResolver](/Users/peter/code/task-world/src/orchestrator/artifacts/resolution.py:24) genuinely needs run/project/worktree routing information, including fallback and same-checkout CAS placement. [run_model_to_domain](/Users/peter/code/task-world/src/orchestrator/db/access/repositories.py:128) converts ORM state into a Pydantic object; there is no demonstrated lazy-ORM navigation through that returned `Run`. The current immutable projection API deliberately hides physical storage behind queries.

**Why this creates regressions:** Shrinking an object based only on local attribute counts can remove facts that downstream helpers need. Conversely, the F01 failure proves that a broad familiar type can hide an important hydration distinction. These are different concerns.

**Affected live paths:** Graph commands/queries, API presentation, artifact-store resolution and deletion, worktree preparation.

**Competing or ghost paths:** Full immutable projection versus query-access views; full metadata `Run` versus graph read models. No universal missing `RunRef`/`GraphRef` is proven.

**Resolution gap:** CONTRACT GAP. Recover transitive field needs and routing fallbacks before replacing a parameter with a reference.

**Minimal human question:** None yet; field propagation and caller contracts should be investigated mechanically first.

**Automatable:** PARTIAL. Direct counts are cached; aliases, forwarded parameters, and callback usage need interprocedural inspection.

## Identity map

| Concept | Identifier, type, and source | Scope, stability, and conversion | API / persistence / gap |
| --- | --- | --- | --- |
| Run | UUID-like `str` from state factory; `RunModel.id` | Database primary key; stable within history. Graph events use a run-scoped aggregate representation. | Run URL, signals, graph event store, worktree branch. No collision found. |
| Routine | YAML `id`; source path; `routine_sha` / `routine_commit`; embedded JSON | Logical name, location, and version are different facts. Run retains embedded configuration. Editing global Agent settings does not edit that snapshot. | Run creation and `RunModel`; input provenance must not be reduced to routine name alone. |
| Step/task definition | `step.id`, `task.id` strings | Task is step-scoped, not globally unique. Current accepted grammar permits the collisions in F03. | Routine schema, graph payload, UI step/task routing. |
| Task region | Unescaped `step/task` string | Intended run-local ownership key; mapping is not lossless for slash-bearing IDs or duplicate same-step tasks. | Graph task-state indexes, progress, clarification/task presentation. |
| Graph node | Generated `node_id` string | Run-scoped node identity; multiple nodes can implement one task. Node ID suffixing can preserve nodes even when their regions collide. | Topology/full-node APIs; projection topology. |
| Execution/lease | `execution_id`, `lease_id`, lease generation | Invocation and admission ownership, distinct from node and task. Cancellation/replay must retain their relationship. | Runner callbacks, execution-attempt projection, dispatch/recovery. |
| Attempt | Phase-local `attempt_number`/`attempt_num` integer | Not a globally ordered identity across workers/verifiers. Comparing counters alone cannot select current evidence. | Task progress and execution metadata; current-owner tests protect this. |
| Accepted output | `record_id` plus producer node/execution and logical candidate IDs | Canonical accepted record identity is distinct from a reusable logical candidate label. | Record store, verifier reports, read models. Current evidence-owner fixes preserve this distinction. |
| Agent | Stable row `id`; unique mutable `name` | CRUD uses ID; routines and compiled nodes store name; late prompt lookup uses current name. | Agent API and profile tables; F02. |
| Model profile | Enum role such as `architect`, plus runner type→model mapping | A role, not a concrete model ID. Agent profile, task profile, run model, and sealed assignment are different inputs. | Settings APIs and runner factory; F04. |
| Artifact | Content digest/reference, schema and owner links, project CAS root | Reference validation and content resolution differ; project/worktree routing determines storage. | Public artifact refs plus private retained evidence; no identity-only path simplification established. |

The first-class immutable records and compound clarification ownership now prevent several earlier identity failures. The remaining problems arise at identifier creation and external mutable-name hydration, rather than proving that all graph identity is unsound.

## State machines and protected contracts

| Lifecycle | Observed transitions/triggers | Side effects and important distinctions |
| --- | --- | --- |
| Run | Kernel tables cover draft/queued/active, pause/resume, cancel, completion and failure. Signal requests become accepted obligations before application. | Public `stopping`, `finalizing`, `blocked`, and `finalization_failed` can reflect obligations, quiescence, and receipts. Do not infer applied state from a queued request or metadata row. |
| Pause | Operator pause, input wait, shutdown, fault and blocked causes are classified by `PauseKind`. | Skipping pending clarification requires confirmation; answers and shutdown continuation bind identified obligations. Free-form diagnostic reason is not necessarily a defect or a competing pause-kind policy. |
| Node/task | Nodes move through planned/ready/running/verification/completion or failure/retirement branches; task progress selects current ownership. | Worker attempt and verifier attempt are phase-local. Historical reports cannot take ownership merely because their counter is larger. |
| Execution | Dispatch/lease admission → running → submission staged → close requested/delivered → completion witnessed → finalized, with recovery branches. | Staged data is not accepted work. Required file-state/snapshot/cleanup effects and close identity remain part of acceptance. Typed attempt phase validation now rejects missing phase fields. |
| Outbox / secondary output | Required effects are queued transactionally, delivered, retried, or retained for recovery. | SQL commit and secondary notification/journal delivery are different outcomes. Retrying an already committed command is not the same as retrying a secondary sink. |

Potential contradictory combinations are guarded rather than represented solely by a single enum: accepted completion with pending required effects, finalization without a witness, reuse of stale evidence, and resume without an explicit replacement runner. This is distributed enforcement of a multi-part contract. The source and tests support several of these guards; the report does not assume exhaustive failure-path coverage.

Three candidates often called “load-bearing accidents” deserve different treatment. The legacy-shaped `Run` interface in F01 has strong evidence on all three axes. Submission/worktree transaction ownership is heavily depended on and sensitive, but is now explicit and purposeful, so accidentalness is not established. The exact approved retirement list and historical failed-run marker look unusual but have documented compatibility contracts and tests; deleting them on aesthetic grounds could restore retired operational visibility or change historical explanations.

## Test evidence quality

The index finds 4,945 Python functions named as tests: 3,659 under unit, 1,276 under integration, and 10 elsewhere. These are declarations, not collected parametrized cases or behavioral coverage percentages. It also finds 229 TypeScript test declarations across 35 `ui/src` files. Fifty-one Python test functions contain private-attribute assertions; that is a review signal, not a verdict that the tests are useless. The sole syntactic Python “patch” candidate is an HTTP `client.patch` call, not mocking. A whole-repository zero-mocking claim is not inferred from this heuristic.

| Sample | Classification | What is and is not proved |
| --- | --- | --- |
| Graph completion witness and cross-protocol invariants | BEHAVIORAL + INTEGRATION | Real command/driver/persistence composition; no model quality claim. |
| Duplicate-step clarification ask/answer/replay | BEHAVIORAL + INTEGRATION | Preserves two normal step-scoped identities; does not cover F03's malformed/duplicate region construction. |
| Actual CLI → TCP → scoped MCP | END-TO-END transport + INTEGRATION | Exact configured URL, scoped tools and process exit for this local CLI case. Docker/remote environment parity remains unknown. |
| General-submission receipt/replay tests | BEHAVIORAL with some IMPLEMENTATION-COUPLED assertions | Protect idempotency and frozen-workspace semantics; runner wire behavior is a separate boundary. |
| Base-URL forwarding unit case | IMPLEMENTATION-COUPLED | Valid wiring evidence. Treating it as proof of network reachability would be tautological; separate TCP evidence now exists. |
| Digest presenter with populated `Run.steps` | BEHAVIORAL at the pure-function boundary, architecture-mismatched fixture | Proves the presenter for supplied data. Does not prove that a repository-hydrated graph `Run` supplies that data. |
| “Future API error handlers” example | IMPLEMENTATION-COUPLED / illustrative | Tests a mapper declared inside the test, not registered production handlers. |
| Joined reliable-plan qualification with scripted transport | BEHAVIORAL + INTEGRATION | Production admission/effect composition for the represented scenarios; not paid-model reliability. |

No defensible repository-wide count of redundant end-to-end tests was established. Broad Git/SQLite fixtures are necessary for some transaction and process contracts; expensive setup alone does not prove a missing boundary. The concrete mismatch is that unit fixtures and selected integration assertions omit the persistence-to-reader semantics in F01. The [test evidence sample](analysis/contracts-evidence.json) records 15 named cases and their limits.

## Lineage and disposition of earlier findings

Raw loose Git commit metadata confirms the October 1 integration and merge. Earlier file-level history comes from the saved September 29 history index and is attributed as inherited evidence. That history records graph/legacy separation, retirement of legacy writers and task rows, and graph-owned run readback. The current source was then independently checked. Detailed creation/modification lineage for every unused symbol was not recovered; the common error hierarchy's original intent remains unknown.

Since the September 29 source manifest, **45 production files changed and three production files were added**; no indexed Python production file was removed in that interval. UI differences were separately indexed. The earlier 21 findings cannot be copied wholesale into this report:

| Earlier finding(s) | Current disposition and evidence limit |
| --- | --- |
| STRUCT-01 import effects | Materially reduced. Earlier largest eager component was five; current largest is two. Fresh app registration loads no scenario/joined qualification modules. Potential lazy/local import coupling remains. |
| STRUCT-02 decision adapter | Fixed in current source: explicit typed dependencies replace the executor-private-state proxy. |
| STRUCT-03 unused detector registry | Removed; live detector and construction registry have distinct roles. |
| STRUCT-04 wording-based qualification errors | Current typed causes and inherited final-review route evidence supersede the old wording rule; route error matrix was not rerun here. |
| STRUCT-05 broad projections | Still a measured enhancement question, not an established identity-only refactor. F09. |
| STRUCT-06 terminal membership | Same full sets, different operation-specific subsets. F08. |
| STRUCT-07 MCP URL | Forwarding-only concern is superseded for the fresh CLI/TCP path; container reachability is still not proven here. |
| STRUCT-08 retired task-detail requests | Current `useTask` uses graph topology/full-node reads. This does not imply that the separate trace reader in F01 was converted. |
| LIFE-01 completed decisions | Direct completed/failed/cancelled admission guard now exists. |
| LIFE-02 pause semantics | Confirmation, shared typed pause classification, warnings and identified continuation are implemented. Free-form reason text alone does not reopen this finding. |
| LIFE-03 retired restore | Exact operational retirement policy now guards visibility without discarding canonical history. Full historical restore was not repeated. |
| LIFE-04 historical marker | Retained read-only compatibility explanation; it does not advance graph execution. |
| LIFE-05 legacy lifecycle example | Removed from current example; the stale AGENTS reference is F05. |
| UI-IDENTITY-01 / -04 | Current source handles stopping polling and unavailable summary state; no browser rerun here. |
| UI-IDENTITY-03 | Ordinary duplicate task IDs across distinct steps are repaired and selected tests pass. F03 is a different accepted-input collision. |
| UI-IDENTITY-05 | Current record/incarnation ownership and phase-local retry metadata are protected by fresh selected tests. |
| CONTRACT-01 | Shared budget constant now replaces the prior independently declared ceiling. |
| CONTRACT-02 | Attempt phase validators strengthened; full serialized phase matrix is inherited final-review evidence, not rerun here. |
| CONTRACT-03 | Owned Codex root join is repaired and freshly tested. F06 isolates a different restart-helper postcondition; descendants remain outside the documented contract. |
| CONTRACT-04 | Joined scripted runner/controller and real MCP evidence now exist for selected paths; universal adapter parity is not established. |

The implementation ledger's prior “complete” result and this report's new discrepancies are not logically incompatible: a scoped repair can close its acceptance criteria while adjacent live readers or configuration inputs retain untested contracts.

## Coverage of the requested failure classes

| Failure class | Result |
| --- | --- |
| Decision Scatter | Profile/settings/factory mismatch is F04. Lifecycle/request/readback layers have separate observed responsibilities. |
| Rule Copies | Terminal predicates compared in F08; no blanket unification justified. |
| Competing Paths | F01 and F04 disagree. Normal SQL append versus empty-DB bootstrap and decision versus general submission are intentional distinctions. |
| Contradictory Needs Hidden Behind Shared Code | F01's `Run` shape; F06's quiescence guarantees; F08's terminal predicates. |
| Ghost Path Overlap | Profile resolver, central errors, retired guidance; framework-spawned collector excluded from dead-code claims. |
| Dead-Code Resurrection Risk | F05/F07; later graph fixes and exception contracts could be bypassed. No measured historical mass reversion claimed. |
| Load-Bearing Accidents | F01 strongest. Purposeful submission/retirement contracts explicitly distinguished from accidents. |
| Identity Drift Risk | Rename and non-lossless region creation reproduced, F02/F03. |
| Missing Reference Objects / Object Drag | Measured and bounded, F09; no universal reference abstraction inferred. |
| Hydration Boundary Confusion | F01/F02/F09 and identity map. |
| Hidden State Machines | Run, obligations, node/task, execution, finalization and outbox mapped above. |
| Test Evidence Quality | Named samples, fresh probes and 47 selected passing cases; no arbitrary coverage score. |
| Test Architecture Mismatch | F01 fixture/data-flow mismatch; F05 stale specialized targets. |
| Hidden Contract Load | Run hydration, mutable prompt binding, region encoding, exit postconditions, transaction receipts and routing fallbacks. |
| Architectural Lineage | Attributed removal/integration history; prior findings reclassified against current source. |

## Summary indicators

| Indicator | Defensible observation |
| --- | --- |
| Decision Scatter | Model selection has a tested fallback helper without a production caller, live settings CRUD, ordinary base-config construction, and a separate live sealed-assignment branch. They do not form one implemented precedence chain. |
| Rule Copies | Three inspected full run-terminal sites agree. At least five node-terminal consumer areas share full membership; callback and dead-source subsets answer different questions. No numeric “duplication score” is warranted. |
| Competing Paths | Graph detail and four old-shape reader endpoints consume different representations. SQL bootstrap, ordinary event append, and secondary output are separate guarded modes, not automatically redundant writers. |
| Ghost Path Overlap | One tested unused error hierarchy, one unused profile-selection helper, and an unreferenced step-schema module are candidates. Two shims and a subprocess module have separate compatibility/dynamic explanations. |
| Dead-Code Resurrection Risk | Contributor guidance and four missing test-file references make retired paths discoverable. Replacing typed domain errors or restoring legacy task writers could bypass later contracts; extent of any future reversion is not quantified. |
| Load-Bearing Accident Risk | The shared `Run` type is the strongest current case: at least three live reader families depend on the historical hydration assumption. Other sensitive boundaries are now explicit and must not be called accidental merely because they are complex. |
| Identity Drift Risk | One real Agent rename breaks a captured-name prompt lookup. Two distinct collision constructions are accepted durably as duplicate task-region identities. Ordinary cross-step duplicate short IDs have separate passing coverage. |
| Object Drag | 22 exact `Run` and 400 exact `GraphProjection` parameter sites. Only five Run sites directly use identity/routing fields, with forwarding caveats; zero projection sites are shown to be ID-only. |
| Hidden Contract Load | The reviewed hotspots depend on empty-versus-unavailable readback, late name hydration, compound-key uniqueness, exact root exit, frozen receipts and accepted-tree finalization. Caller counts are bounded where known; no unsupported total is assigned. |
| State-Machine Ambiguity | Several coordinated state machines remain, but request/applied/public/attempt ownership is now documented and typed in important places. F06 retains an unverified exit postcondition; F08 is semantic drift risk rather than observed conflicting states. |
| Behavioral Test Coverage | 4,945 Python test declarations and 229 UI declarations are inventory counts only. Forty-seven selected cases pass. Independent API probes expose a readback mismatch that those cases do not assert. |
| Architectural Lineage Ambiguity | The graph-only execution direction and legacy retirement are well supported. Residual settings/resolver reachability and common-error intent are less clear. A current report must carry source binding because 48 production files were changed/added after the prior snapshot. |

No large refactor is proposed. Safe remediation first needs the small product decisions attached to F01–F04, exact counterexamples at their owning boundaries, and preservation of the existing submission, lifecycle, identity, and finalization contracts. F06 needs a direct mechanical postcondition check before broader process-ownership conclusions. The latent risks and object-reference enhancement do not need to expand the stabilization scope.
