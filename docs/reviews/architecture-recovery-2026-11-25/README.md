# Architecture recovery for Orchestrator

**November 25, 2026 · current working files in `task-world`**

A startup retry changed the verdict on completed work. In a disposable copy of a passing evaluation, Orchestrator successfully redelivered a snapshot cleanup. The event named the system as its actor. The graph counted one manual intervention. Reading the result returned a pass, and recording that same result returned a failure. The work product and its Git tree stayed the same throughout the comparison. [Recorded observations](observations.json) · [Current regression probe](probe_evaluation.py)

This explains one way a small change can break an apparently unrelated feature. The cleanup producer already carried an actor. A later consumer assigned a new meaning to the event type without checking that actor. Similar changes in meaning occur at the operator interface and when old routines are rediscovered. The frequency of customer incidents and the role of AI-assisted authorship remain unknown.

| Same input | One live path | Another live path |
| --- | --- | --- |
| Settled single-batch evaluation after automatic cleanup | Result preview returned `passed=true` with no violations | Recording returned `passed=false` for intervention |
| Active run waiting for a human approval | Detail counted one action. Fleet and pending-actions identified it | Evidence digest returned an empty blocker list and marked graph facts partial |
| `cli_subprocess` configured with command `codex` | Evidence digest reported `supported` | Driver refused the command before starting a runner |
| Two recent runs, one matching repo, `limit=1` | General run list returned both | Fleet returned the one match |
| The same routine files in a configured directory and on a project branch | The routine library returned 21 | Project discovery returned 23, including two variants archived in Git history |

The first four findings were the stabilization blockers at the time of the review. Their implementation and verification are recorded in [cleanup, verdict and actionable input](stability-blockers.md) and [Codex CLI graph execution](codex-cli-graph.md). The report also records a filter inconsistency, a documented regression, working safeguards, and two paths that resemble the retired engine. The [evidence guide](evidence-guide.md) contains the reachability model, identity map, state transitions, object-use counts, test classifications, and lineage. The [compressed structural index](structural-index.json.gz) binds those observations to the files actually examined.

## The architecture in use

A routine supplies declared step and task owners, phase Agents and model profiles. Creation saves run metadata and the embedded routine. Starting a graph goes through worktree preparation, an identified lifecycle request and a signal consumer. The driver loads accepted graph facts. The controller applies a pure command to an immutable projection and commits graph events and required effects. A dispatcher delivers effects into the selected adapter. Runner output acquires authority through a staged submission, a completion witness and finalization. Public status also depends on pending signals and the receipt for the accepted Git tree. [Creation](../../../src/orchestrator/workflow/run_lifecycle.py#L112) · [Lifecycle service](../../../src/orchestrator/graph_runtime/lifecycle_service.py#L280) · [Controller](../../../src/orchestrator/graph_runtime/controller.py#L239) · [Finalization](../../../src/orchestrator/workflow/graph_finalization.py#L194)

```mermaid
flowchart LR
    U[UI or CLI] --> L[Lifecycle request]
    L --> S[Signal and identified obligation]
    S --> D[Consumer and graph driver]
    D --> C[Command acceptance]
    C --> E[SQL events and graph projection]
    C --> Q[Durable side effects]
    Q --> R[Selected runner in its worktree]
    R --> W[Staged output and completion witness]
    W --> C
    E --> F[Accepted Git tree and commit receipt]
    E --> V[Operator readback]
    F --> V
    S --> V
```

There are two durable event namespaces in the same SQL table, plus disposable read models and a secondary JSONL journal. A request can be accepted before its graph transition occurs. A graph can complete before its worktree receipt exists. A runner can submit before it has finished writing. Each distinction has an observable consequence below. [SQL event keys](../../../src/orchestrator/db/orm/models.py#L123) · [Graph append](../../../src/orchestrator/graph_runtime/store.py#L2572) · [Public lifecycle](../../../src/orchestrator/graph_runtime/lifecycle_view.py#L158)

## Findings

**Status** describes the central claim. OBSERVED identifies direct code, history or probe evidence. DERIVED identifies a mechanical consequence. CONTRADICTED identifies incompatible answers to the stated question. ORPHANED applies inside the indexed repository. LIKELY INTENT and UNKNOWN are used explicitly where product meaning or external reach cannot be established. **Automatable** describes whether the behavior-preserving decision can be settled mechanically. A regression can be reproduced even when product policy still requires a human answer.

### 1. Automatic cleanup counts as manual intervention

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Hidden Contract Load | STABILITY BLOCKER | HIGH | CONTRADICTED | PARTIAL |

**Concept** Who intervened in a supposedly uninterrupted evaluation. **Observed symptom** An automatic restart cleanup increased `manual_outbox_requeues` from 0 to 1 and a settled evaluation lost its qualification.

**Detection evidence** The only explicit production emitter of `outbox_requeued` found in this checkout is `requeue_failed_snapshot_cleanups_for_startup`. It writes a system actor and the operator string `startup-cleanup-recovery`. The reducer increments the manual counter for every event of this type. A focused test uses a human actor, which exercises a different case. The disposable probe ran the real startup requeue and redelivery on one previously acknowledged cleanup whose delivery row it set to failed. [Producer](../../../src/orchestrator/graph_runtime/outbox.py#L395) · [Reducer](../../../src/orchestrator/graph/projections.py#L1215) · [Human-actor test](../../../tests/unit/test_verification_lifecycle_history.py#L75) · [Probe results](observations.json)

**Why this creates regressions** An event originally meant to audit a retry now determines qualification. A change in housekeeping frequency can change product evaluation results. **Affected live paths** Startup recovery, event replay/checkpointing and single-batch verdict recording. **Competing or ghost paths** Human requeue exists as accepted event data and a replay fixture. The enumerated HTTP and Click registrations expose no manual requeue command. [Recovery caller](../../../src/orchestrator/graph_runtime/recovery.py#L144) · [Qualification consumer](../../../src/orchestrator/graph_runtime/evaluation_protocol.py#L42)

**Resolution gap** CONCEPT GAP. The producer establishes agency. The frozen case leaves the treatment of automatic maintenance unresolved. **Minimal human question** Should a successful automatic cleanup retry disqualify a run that required no human help?

### 2. Reading and recording an evaluation apply different pass rules

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Decision Scatter | STABILITY BLOCKER | HIGH | CONTRADICTED | PARTIAL |

**Concept** The verdict on a settled evaluation. **Observed symptom** At graph position 322, GET returned HTTP 200, `passed=true` and no violations. POST to the same run’s `/record` endpoint returned HTTP 200, `passed=false` and one intervention violation. The batch then read `failed`. The discrepancy recurred in an independently created fixture at position 321. Within each fixture both endpoints read the same position and accepted tree.

**Detection evidence** Both routes use the frozen oracle and settlement checks. The record route additionally calls `enforce_current_evaluation_protocol` inside a write transaction, then persists the verdict. The adapter also considers newer decision families and recorded human governance. The probe changed one delivery condition in a copy of a completed scripted case. Recovery finished, and both routes inspected the same resulting graph. [GET](../../../src/orchestrator/api/routers/model_evaluation.py#L179) · [POST](../../../src/orchestrator/api/routers/model_evaluation_batch.py#L38) · [Protocol adapter](../../../src/orchestrator/graph_runtime/evaluation_protocol.py#L22) · [Reproduction](probe_evaluation.py)

**Why this creates regressions** Updating the live evaluation standard can change batch progression while leaving the operator’s preview green. Even a different policy on automatic cleanup would leave two sites to check for the next accepted intervention. **Affected live paths** Evaluation preview, recording, batch status and subsequent case admission. **Competing or ghost paths** The frozen oracle supplies the historical comparison. The current protocol supplies additional qualification rules. Both execute. [Recording and sequence](../../../src/orchestrator/graph_runtime/evaluation_authority.py#L905) · [Retained revision replay](../../../tests/integration/test_evaluation_current_protocol.py#L16)

**Resolution gap** BEHAVIOR GAP. LIKELY INTENT applies to preserving the frozen oracle as a historical baseline. Whether the operator-facing preview promises that baseline or today’s qualification remains UNKNOWN. **Minimal human question** Should the preview of a settled case show the verdict that recording it now would save?

### 3. An approval disappears between the fleet and the evidence digest

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Competing Paths | STABILITY BLOCKER | HIGH | CONTRADICTED | PARTIAL |

**Concept** A run that needs an operator response. **Observed symptom** On the same active human gate, fleet selected the run for `needs_input`, detail counted one action and pending-actions returned `approval`. The evidence digest returned `blockers=[]`. Its `graph_facts_status` was `partial`.

**Detection evidence** Two live readers have different breadth. `get_pending_actions` returns clarification records. `read_actionable_actions` includes those and derives actionable gates from current state, lease and decision evidence. Four production call sites use the broader method. The digest calls the narrower method directly even though its presenter accepts both action types. [Readers](../../../src/orchestrator/graph_runtime/lifecycle_service.py#L444) · [Digest selection](../../../src/orchestrator/api/routers/runs.py#L1179) · [Presenter](../../../src/orchestrator/api/presenters/evidence_digest.py#L454) · [Gate proof](../../../tests/integration/test_graph_decisions_api.py#L1000)

**Why this creates regressions** Adding an action to the central operator list leaves the incident summary unchanged. Replacing the narrow reader also requires preserving the broader reader’s distinction between confirmed empty and incomplete. **Affected live paths** Dashboard, run detail, pending-actions, graph decisions and evidence digest. **Competing or ghost paths** Both methods are live. A future/planned gate and an actionable gate already have different tested meanings. [Pending-actions route](../../../src/orchestrator/api/routers/clarifications.py#L178) · [Incomplete attention case](../../../tests/integration/test_graph_decisions_api.py#L1097)

**Resolution gap** CONTRACT GAP. The digest can legitimately contain partial graph evidence. Its contract for known operator actions is unclear. **Minimal human question** Should every approval offered by “Needs Input” also appear as a blocker in that run’s digest?

### 4. A supported runner family can contain a refused configuration

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Decision Scatter | STABILITY BLOCKER | HIGH | CONTRADICTED | PARTIAL |

**Concept** Whether the selected runner can execute this graph. **Observed symptom** With `cli_subprocess` and command `codex`, the digest said `supported` before and after the driver refused to run. The driver named the unsupported command. No agent started.

**Detection evidence** The digest checks membership in the set of graph-capable families. The driver checks membership and then the concrete configuration. The CLI adapter’s graph callback path requires the command basename `claude`. The registration probe found four selectable factories and three graph-capable families in this environment. Tool discovery, protocol support and physical process ownership are separate facts. [Digest](../../../src/orchestrator/api/routers/runs.py#L1183) · [Configuration predicate](../../../src/orchestrator/runners/agent_factory.py#L102) · [Driver admission](../../../src/orchestrator/workflow/graph_driver.py#L581) · [Driver test](../../../tests/integration/test_graph_run_driver.py#L1790)

A follow-up exercised the installed Codex CLI 0.172.0 through the subprocess adapter in a disposable directory. The graph driver’s earlier refusal happens before launch. Invoking the adapter directly exposed another failure. Its default `codex exec --full-auto --json` exited 2 with `unexpected argument '--full-auto' found`, with no model selected. The factory test uses a substitute executable that records its arguments and accepts the obsolete flag. The July 21 project review already recorded the missing Codex graph connection. Today’s adapter supplies the per-execution tools only to `claude`. [Launch arguments](../../../src/orchestrator/runners/agents/claude_cli/factory.py#L71) · [Factory test](../../../tests/unit/test_cli_agent.py#L297) · [Graph tool configuration](../../../src/orchestrator/runners/agents/claude_cli/agent.py#L489) · [July review](../../../docs/dynamic-graph/re-evaluation-2026-07-18.md#L32) · [Installed-binary and transport observations](observations.json)

**Why this creates regressions** Adding an executable or transport to one family changes the choices a user can make. A family-only readout can keep reporting support after dispatch has acquired a more specific requirement. **Affected live paths** Selection and configuration, evidence digest and graph execution. **Competing or ghost paths** `codex_server` has its own adapter. The CLI command named `codex` and the historical `retired` marker have different execution contracts. [Factory](../../../src/orchestrator/runners/agent_factory.py#L70) · [Recorded comparison](observations.json)

**Resolution gap** CONTRACT GAP. The type and concrete command are already available. **Minimal human question** When the digest says “supported,” should that mean the run can start with the command currently selected?

**Implementation follow-up, November 25.** Codex CLI now submits through the execution’s graph tools, and the digest uses driver admission’s configuration check. The original findings above describe the checkout before the fix. [Installed CLI proof and regression coverage](codex-cli-graph.md)

### 5. Combining run filters can return another repository’s run

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Rule Copies | LATENT RISK | HIGH | OBSERVED | PARTIAL |

**Concept** Which runs belong in a filtered result. **Observed symptom** Given two recent runs from different repositories, the general list returned both for an exact repository name and `limit=1`. Fleet returned one.

**Detection evidence** `list_runs` chooses recency, repository or status through ordered branches. It applies status after building responses and applies the limit only in the unfiltered branch. Fleet applies its predicates together, counts matches and then selects a page. Repository-only filtering on the general endpoint uses equality. Fleet uses a case-insensitive substring. The probe used an exact name so substring matching could not account for the difference. [General list](../../../src/orchestrator/api/routers/runs.py#L880) · [Fleet](../../../src/orchestrator/api/routers/runs.py#L930) · [Repository lookup](../../../src/orchestrator/db/access/repositories.py#L243) · [Probe inputs](observations.json)

**Why this creates regressions** A filter can pass its single-parameter test and silently drop a second constraint. **Affected live paths** Both REST lists. The current dashboard calls fleet, which bounded the impact in this comparison. **Competing or ghost paths** The Click list independently combines exact repo and public status. It exposes a smaller parameter set. Fleet’s global counters and paging serve a distinct use case. [Dashboard](../../../ui/src/pages/Dashboard.tsx#L131) · [Click list](../../../src/orchestrator/cli/runs.py#L45)

**Resolution gap** BEHAVIOR GAP. The general route documents a maximum but also describes an unfiltered default. **Minimal human question** On the general list, should a recent-runs request for one repository honor both that repository and the requested maximum?

### 6. A matching graph position does not settle a stop or completion request

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Hidden State Machines | LATENT RISK | HIGH | OBSERVED | YES |

**Concept** Permission to start work or complete a run. **Observed symptom** A command planned against the current graph can become inadmissible before commit, even if its graph position still matches. A graph labeled completed internally can still appear as finalizing or blocked to the operator.

**Detection evidence** The controller plans outside the write lock and rechecks pending stops or required effects inside `BEGIN IMMEDIATE`. A real SQLite test introduces a required effect after planning without moving the graph head and verifies completion is refused. The public lifecycle view additionally reads signal obligations and accepted-tree receipts. Resuming finalization can supply a missing receipt without reopening the DAG. [Commit-time guard](../../../src/orchestrator/graph_runtime/controller.py#L446) · [Race counterexample](../../../tests/integration/test_graph_controller_transactions.py#L152) · [Public status](../../../src/orchestrator/graph_runtime/lifecycle_view.py#L291) · [Finalization-only resume](../../../tests/integration/test_graph_lifecycle_product_readback.py#L1692)

**Why this creates regressions** Using graph version as the sole concurrency check would admit work after an operator stopped it or declare success while a required effect remains. **Affected live paths** Signal consumer, scheduler, callback execution, restart recovery, status presentation and worktree retention. **Competing or ghost paths** The metadata row still has a `status` field. Graph-aware readers consult the lifecycle view. The UI has a further polling definition of terminal that includes `failed`, although an operator can resume some failed graphs. Polling alone cannot establish available actions. [Metadata row](../../../src/orchestrator/db/orm/models.py#L32) · [Action policy](../../../src/orchestrator/graph_runtime/lifecycle_view.py#L63) · [UI polling](../../../ui/src/hooks/useApi.ts#L25)

**Resolution gap** NONE / MECHANICAL for the transaction guard and finalization rule. The surviving tests exercise both boundaries. **Minimal human question** None for preserving those behaviors. The lifecycle table in the [evidence guide](evidence-guide.md#state-transitions) specifies their inputs.

### 7. A submitted candidate can still lose authority over its worktree

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Contradictory Needs Hidden Behind Shared Code | LATENT RISK | HIGH | OBSERVED | YES |

**Concept** When submitted work becomes safe for another node to consume. **Observed symptom** The runner can receive `durably_staged` and still have its candidate withheld. In the integration counterexample the workspace changes after submission. Recovery restores the tracked file and preserves unrelated dirt before retry.

**Detection evidence** Both decision and general submission retain snapshot evidence. The completion coordinator waits for the earlier writer, captures the final boundary, witnesses completion, and validates the staged and final snapshots. A later independent gate can still reject a verified batch if the required acceptance check or audit is absent. The evidence binds distinct records to the candidate being evaluated. [Decision submission](../../../src/orchestrator/graph_runtime/decision_submission.py#L943) · [General submission](../../../src/orchestrator/graph_runtime/general_submission.py#L406) · [Witness and finalization](../../../src/orchestrator/graph_runtime/completion.py#L226) · [Final gate](../../../src/orchestrator/graph/reliable_plan_policy.py#L1752)

**Why this creates regressions** Publishing an output at the first acknowledgement lets a successor consume a tree the original runner can still change. Treating a passed batch report as complete removes a separate acceptance check. **Affected live paths** Scoped MCP and native runner submissions, outbox delivery, retry, downstream execution and accepted-tree finalization. **Competing or ghost paths** Both submission formats are live. The scripted runner drives the production handoff in the regression test. Physical process cessation has a separate proof using OS identities. [Boundary mismatch](../../../tests/integration/test_graph_runner_e2e.py#L2496) · [Staged result without witness](../../../tests/integration/test_graph_cross_protocol_invariants.py#L88) · [Surviving-root test](../../../tests/integration/test_graph_run_driver.py#L2829)

**Resolution gap** NONE / MECHANICAL for the distinction between staging, witnessing and acceptance. Backend-specific evidence limits are in the [guide](evidence-guide.md#state-transitions). **Minimal human question** None for preserving the observed boundary.

### 8. Plan repair lost a successor’s remaining planning allowance

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Architectural Lineage | LATENT RISK | HIGH | OBSERVED | PARTIAL |

**Concept** Which accepted plan revision, failed candidate and remaining planning allowance govern the next worker. **Observed symptom** In the retained November incident `d19bb908`, an amended plan passed independent verification. Four deliveries then failed to start its successor. Public readback reported missing runner execution. This is a historical failure with a tested repair.

**Detection evidence** The incident record traces a missing parent planning horizon. Inheritance overwrote the requested remaining allowance of one with zero. Current prompt construction exposes the phase and plan evidence, ingress validates the allowed decision, and amendment compilation binds the successor and failed report. Current replay tests exercise the propagation and require an invalid horizon to receive a causal failure before runner start. [Incident record](../real-model-qualification/amendment-dispatch-builder-2026-11-13.json) · [Prompt](../../../src/orchestrator/graph_runtime/prompts.py#L819) · [Decision ingress](../../../src/orchestrator/graph/correction_decision.py#L875) · [Amendment compiler](../../../src/orchestrator/graph/reliable_plan_amendment.py#L194) · [Captured failure replay](../../../tests/integration/test_amendment_dispatch_authority.py#L288)

**Why this creates regressions** A planner can emit an individually valid field and a verifier can accept the plan, while the constructor for the next node overwrites the field. Changing transport retries then hides or repeats a deterministic decision failure. **Affected live paths** Reliable-plan repair, verification, successor construction and dispatch. **Competing or ghost paths** Replacing an initial, unaccepted plan and amending an accepted plan are separate phases. The earlier incident `99201db3` concerns the former. Its permissible edits differ. [Earlier incident](../real-model-qualification/plan-recovery-five-whys-2026-11-12.json) · [Repair evidence](../real-model-qualification/amendment-repair-requirements-2026-11-13.json)

**Resolution gap** NONE / MECHANICAL for preserving horizon and causal bindings in the replayed cases. Success rates for future model-authored repairs remain UNKNOWN. **Minimal human question** None to establish the historical cause. Such a rate would require different evidence.

### 9. A retired task lookup still looks like the owner of task identity

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Dead-Code Resurrection Risk | LATENT RISK | HIGH | ORPHANED | PARTIAL |

**Concept** The identity of a task within a run. **Observed symptom** Code written against the in-memory factory object can find a runtime task before persistence and lose it immediately after reload. An unscoped search can also select a task from the wrong step.

**Detection evidence** The factory really creates ephemeral step and task IDs. `run_model_to_domain` deliberately returns `steps=[]`. The live presenter reconstructs tasks from the embedded routine, explicit owners and bounded graph progress. `resolve_step_config_id_for_task` walks `run.steps` and has zero caller sites, exports or registrations found. The separate `find_task_config` can return the first step-local match. Its internal callers have no traced live path, though the function is publicly exported and tested. Live activity labels require an unambiguous owner. The pairs `("a/b","c")` and `("a","b/c")` produce distinct opaque regions. [Factory](../../../src/orchestrator/state/factory.py#L125) · [Repository conversion](../../../src/orchestrator/db/access/repositories.py#L108) · [Old lookups](../../../src/orchestrator/workflow/service.py#L60) · [Live labels](../../../src/orchestrator/api/presenters/graph_readback.py#L15) · [API owner test](../../../tests/integration/test_task_owner_identity.py#L32)

**Why this creates regressions** Rewiring the old traversal into graph readback could erase visible tasks, misattribute an approval, or restore generated IDs in an API that now uses scoped declared IDs. The factory itself is live in run creation. **Affected live paths** Creation, run detail, trace/activity labels, clarification URLs and bounded progress. **Competing or ghost paths** The ORPHANED status applies to the runtime-ID traversal. The first-match utility is TEST ONLY within traced use plus an externally importable name. Git records the September retirement and the later graph identity repair. [Graph summaries](../../../src/orchestrator/api/presenters/graph_steps.py#L64) · [Region identity](../../../src/orchestrator/graph/task_identity.py#L9) · [First-match test](../../../tests/unit/test_auto_verify_helpers.py#L106) · [History in guide](evidence-guide.md#lineage)

**Resolution gap** CONTRACT GAP for removing the public helper. Identity inside the application is already established. **Minimal human question** Does any external routine authoring tool still depend on looking up a task by its name-like ID without specifying its step?

### 10. A secondary-output error can follow a successful SQL commit

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Hidden Contract Load | LATENT RISK | HIGH | OBSERVED | YES |

**Concept** What a failed event-writing call permits its caller to retry. **Observed symptom** The database can contain the accepted command while delivery to a secondary observer still needs to be retried.

**Detection evidence** `commit_with_event_outbox` commits the session, then flushes queued observer batches in FIFO order. A failure preserves the undelivered suffix in `CommittedSecondaryOutputError`. The graph controller distinguishes that result from failure to commit a command. The index found 41 calls to the commit helper from 35 functions in 12 production modules. This is a count of exposed callers. Direct dependence on the exceptional return path was demonstrated in the controller. [Commit contract](../../../src/orchestrator/db/access/event_outbox.py#L48) · [Retry implementation](../../../src/orchestrator/db/access/event_outbox.py#L82) · [Controller failure test](../../../tests/integration/test_graph_controller_transactions.py#L394)

**Why this creates regressions** Retrying the entire logical command after an observer failure can duplicate intent. Making the journal the ordinary writer also reverses the recovery relationship. **Affected live paths** Run/worktree writes, signal application, graph commands, evaluation recording and journal recovery. **Competing or ghost paths** The SQL graph side-effect outbox delivers runner/cleanup work. The session observer queue delivers secondary outputs after commit. Bootstrap validates all journal segments and imports only into an empty event store. Backup restoration replaces an offline database. These are intentional distinctions with separate failure semantics. [Graph outbox](../../../src/orchestrator/graph_runtime/outbox.py#L202) · [Startup](../../../src/orchestrator/api/app.py#L328) · [Bootstrap](../../../src/orchestrator/db/bootstrap.py#L74) · [Backup restore](../../../src/orchestrator/db/recovery/backup.py#L187)

**Resolution gap** NONE / MECHANICAL for deciding which operation to repeat after the two failure types. **Minimal human question** None for preserving the committed command and retrying its outstanding secondary output.

### 11. Full run and execution objects conceal different hydration needs

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Hydration Boundary Confusion | ENHANCEMENT | MEDIUM | DERIVED | PARTIAL |

**Concept** How much state an existence check, presentation row or execution receipt really needs. **Observed symptom** Three graph endpoints call `service.get_run(run_id)` and discard the returned `Run` before asking the graph store for their own data. Conversely, a response builder that directly touches only `run.id` forwards the whole object to another presenter that reads many fields.

**Detection evidence** The repository query loads the ORM model and converts JSON, usage and timestamps into a Pydantic run. It supports deferring embedded routine JSON, with a matching conversion flag. The supervision query already returns an ID-only `GraphLivenessRecord`. Of 126 functions with an exactly annotated `GraphDispatchContext` parameter, 12 use only execution identity, 1 reads a routing field, 30 directly read other fields, 79 forward or otherwise use the whole value, and 4 do not use the parameter. [Health routes](../../../src/orchestrator/api/routers/graph.py#L869) · [Repository mapping](../../../src/orchestrator/db/access/repositories.py#L92) · [Supervision reference](../../../src/orchestrator/db/access/repositories.py#L269) · [Measured object uses](evidence-guide.md#object-use-and-hydration)

**Why this creates regressions** Replacing the run with an ID at the apparent boundary can drop metadata or change which error a missing run produces. Carrying every field across a receipt boundary also makes it easy for a new reader to use an old projection. **Affected live paths** Health/diagnostics, lists and detail, dispatch receipts and prompt construction. **Competing or ghost paths** ID-only supervision, deferred list metadata and full dispatch hydration each have live uses. The index does not establish hidden ORM I/O inside the Pydantic objects. [Response forwarding](../../../src/orchestrator/api/routers/runs.py#L580) · [Dispatch context assembly](../../../src/orchestrator/graph_runtime/dispatch.py#L1083)

**Resolution gap** CONTRACT GAP. The confirmed candidates are existence checks. Preserving their missing-run error is measurable. **Minimal human question** Should a health request for a known run remain readable if unrelated run metadata cannot be decoded?

### 12. Two test levels can give duplicate evidence for the same behavior

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Test Architecture Mismatch | LATENT RISK | HIGH | OBSERVED | YES |

**Concept** How many independent boundaries a passing test result represents. **Observed symptom** A repository round-trip test in the unit suite and a test in the integration suite both pass with the same empty task list. Both exercise identical test code and local in-memory SQLite fixtures.

**Detection evidence** Comparing same-qualified test names across the two folders identified 22 identical full test declarations across three pairs of files. Twelve cover the event store, eight cover run repositories and two cover database behavior. All shared file-local fixture/helper declarations in the three pairs also match structurally. The API test of compound task owners supplies genuinely different evidence. [Unit round trip](../../../tests/unit/test_repositories.py#L231) · [Integration round trip](../../../tests/integration/test_repositories.py#L199) · [Owner API test](../../../tests/integration/test_task_owner_identity.py#L32) · [Pair list](observations.json)

**Why this creates regressions** Two green suites can give the impression that persistence and HTTP presentation both passed when each exercised the same repository call. **Affected live paths** The inferred confidence concerns SQL event writes, run retrieval and their API consumers. The duplicate tests have TEST ONLY reachability. **Competing or ghost paths** Real route, Git and process tests cover additional boundaries. Their cost by itself says nothing about redundancy. [Test evidence by boundary](evidence-guide.md#test-evidence)

**Resolution gap** NONE / MECHANICAL for counting corroboration. Suite selection, conftest hooks and markers can still differ. **Minimal human question** None to establish that the matching test bodies are repeated evidence.

### 13. Two archived routines reappear in project discovery

| Category | Scope | Confidence | Status | Automatable |
| --- | --- | --- | --- | --- |
| Ghost Path Overlap | LATENT RISK | HIGH | OBSERVED | PARTIAL |

**Concept** Which versions of a routine operators can select. **Observed symptom** The routine library showed 21 routines. The project-branch endpoint showed the same 21 plus `idea-to-plan` and `idea-to-plan-optimized`. Both additional paths contain `routines/_archived/`.

**Detection evidence** The probe committed the working routine directory into a disposable repository and presented the same bytes to both real routes. Filesystem discovery searches the root and one directory below it. Branch discovery accepts any descendant ending in `/routine.yaml` or `/routine.yml`. The library also consults SQL archive metadata keyed by routine ID and source. The branch discovery path reads Git. Commit `debe5c460` describes archiving these variants on April 6. [Filesystem search](../../../src/orchestrator/config/routines/discovery.py#L48) · [Branch search](../../../src/orchestrator/config/routines/discovery.py#L157) · [Archive metadata](../../../src/orchestrator/api/routers/routines.py#L95) · [Branch endpoint](../../../src/orchestrator/api/routers/repos.py#L227) · [Probe outputs](observations.json)

**Why this creates regressions** Moving a superseded definition out of the library’s search depth still leaves it visible in another selector. The UI gives project IDs precedence over matching library IDs. An old definition can therefore be offered with the project’s other routines. **Affected live paths** Configured routine library, project-branch list/detail, and the project routine selector. **Competing or ghost paths** The two archived templates are LIVE VIA SPECIAL CASE through branch discovery. Their names and location alone would incorrectly suggest they were unreachable. [UI grouping](../../../ui/src/components/routineGrouping.ts#L15)

**Resolution gap** BEHAVIOR GAP. The April archive commit supports the LIKELY INTENT that the scoped routine superseded these variants. The effect of archival on the project selector remains UNKNOWN. **Minimal human question** Should a routine under `routines/_archived/` still be offered when someone chooses a project branch?

## Summary indicators

Four product decisions affect the current blockers. Should automatic cleanup affect qualification? Should the preview show the verdict recording will save? Should every actionable approval appear in the digest? Should “supported” apply to the executable the operator actually selected?

| Indicator | What was measured or recovered |
| --- | --- |
| Decision Scatter | Two verdict policies consume the same settled case. Two runner capability checks disagree for a supported family’s refused command. Lifecycle action admission, by comparison, shares a public view and a kernel rule. |
| Rule Copies | Two HTTP selection rules combine recency, repository and limits differently. Initial planning, correction and post-acceptance amendment have separate evidence requirements. The November incident identifies one field that differed across handoffs. |
| Competing Paths | Two live action readers have four broad-reader call sites and two narrow-reader call sites, one inside the broader reader. The two verdict paths exercised opposite results. Other plurality serves different transactions, notably graph effects, secondary observers, journal bootstrap and offline restore. |
| Ghost Path Overlap | One in-package runtime-task traversal has no identified caller. A public first-match lookup overlaps live owner resolution and has test-only internal use. Two historically archived routines are still listed through project-branch discovery. |
| Dead-Code Resurrection Risk | One reintroduced traversal can produce no tasks after reload. The other can silently select the wrong step. Neither reproduces opaque region ownership or dynamic progress. |
| Load-Bearing Accident Risk | A pre-existing system retry event now changes an evaluation. Its lost actor distinction is observable. A broad execution parameter and a compatibility-shaped run object have narrower, measured dependencies. [Assessment](evidence-guide.md#load-bearing-details) |
| Identity Drift Risk | Run row ID, graph aggregate, local graph version and global SQL cursor have different scopes. A task ID can repeat across steps. Execution and physical ownership need a lease generation and stronger process identity. [Identity map](evidence-guide.md#identity-map) |
| Object Drag | 12 of 126 measured execution-context consumers are directly identity-only. Zero of 17 exactly typed run consumers meet that conservative criterion. Seven of those 17 forward or otherwise use the whole run. A general-purpose reference replacement has insufficient evidence. |
| Hidden Contract Load | 41 production calls expose callers to commit-before-observer ordering. A second hidden contract ties candidate acceptance to a final witness. Both have executable counterexamples. |
| State-Machine Ambiguity | Accepted request, applied graph transition, joined process and accepted-tree receipt describe different facts. Public status has ten named values. Fleet also reports unknown when it cannot establish status. [State transitions](evidence-guide.md#state-transitions) |
| Behavioral Test Coverage | 39 selected Python cases and 12 UI cases passed. Two disposable investigations compared actual endpoints or driver outcomes. The five-case evaluation control passed using zero model calls. The 22 duplicate declarations and 11,886 lexical test-to-production call candidates are measures of source structure, not coverage percentages. |
| Architectural Lineage Ambiguity | Of 1,072 indexed Python and TS/TSX files in the working checkout, 268 differ from main HEAD and 82 are absent there. Against the October 28 cutover object, 114 differ and 68 are absent. Versioned October fixes, November incident records and fresh reproductions carry different evidentiary weight. |

